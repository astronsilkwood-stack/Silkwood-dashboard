"""Owner portal: login, ingest, pages, invoices, and staff hours. Uses a temp SQLite file."""
import gzip, http.client, http.server, json, os, re, sys, tempfile, threading, unittest
from datetime import datetime, date
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tools" / "fixtures"
os.environ["DATABASE_URL"] = ""
os.environ["DATABASE_URL_UNPOOLED"] = ""
os.environ["STAFF_PIN"] = "9999"
os.environ["SMTP_HOST"] = ""
os.environ["PORTAL_COOKIE_SECURE"] = "0"
os.environ["PORTAL_INGEST_KEY"] = "test-ingest-key"
os.environ["PORTAL_ADMIN_USER"] = "astron"
os.environ["PORTAL_INSIGHTS_GENERATE"] = ""
os.environ["SILKWOOD_DB"] = str(Path(tempfile.mkdtemp()) / "silkwood.db")
sys.path.insert(0, str(ROOT))
from argon2 import PasswordHasher
PASSWORD = "correct-horse-battery"
ORIGINAL_HASH = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1).hash(PASSWORD)
os.environ["PORTAL_ADMIN_PASSWORD_HASH"] = ORIGINAL_HASH
import server
import portal
import portal_hospo

FIXED = datetime(2026, 11, 11, 15, 0, tzinfo=server.TZ)
server.now = lambda: FIXED


def load(name):
    return json.loads((FIXTURES / name).read_text())


class PortalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.STAFF_PIN = "9999"
        server.init()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        os.environ["PORTAL_ADMIN_PASSWORD_HASH"] = ORIGINAL_HASH
        os.environ["PORTAL_INGEST_KEY"] = "test-ingest-key"
        os.environ["PORTAL_INSIGHTS_GENERATE"] = ""
        c = server.db()
        c.execute("DELETE FROM portal_login_attempts")
        c.execute("DELETE FROM portal_roster_audit")
        c.execute("DELETE FROM portal_roster")
        c.execute("DELETE FROM portal_people")
        c.execute("DELETE FROM portal_contract_payments")
        c.execute("DELETE FROM portal_contract_entries")
        c.execute("DELETE FROM portal_contractors")
        c.execute("DELETE FROM portal_blobs WHERE dataset='pay-rates'")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='pay-rates'")
        c.execute("DELETE FROM portal_meta WHERE k='pay-rates'")
        c.execute("DELETE FROM portal_xero_pnl")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='xero-pnl'")
        c.execute("DELETE FROM portal_meta WHERE k='xero-pnl'")
        c.execute("DELETE FROM portal_rent_rates")
        c.execute("DELETE FROM portal_pnl_adjustments")
        c.execute("DELETE FROM portal_meta WHERE k='pnl-adjustment-seeds'")
        c.execute("DELETE FROM portal_invoice_payments")
        c.execute("DELETE FROM portal_supplier_categories")
        c.execute("DELETE FROM portal_item_categories")
        c.execute("DELETE FROM portal_dept_sales")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='sales-by-department'")
        c.execute("DELETE FROM portal_meta WHERE k='sales-by-department'")
        c.execute("DELETE FROM portal_sales_today")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='sales-today'")
        c.execute("DELETE FROM portal_meta WHERE k='sales-today'")
        c.execute("UPDATE portal_users SET password_hash=? WHERE username='astron'", (ORIGINAL_HASH,))
        c.commit(); c.close()
        self.jar = {}

    def request(self, method, path, body=None, headers=None, cookies=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        if cookies:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if body is not None and not isinstance(body, bytes):
            body = body.encode()
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        cookies_out = []
        simple = {}
        for key, value in resp.getheaders():
            simple[key] = value
            if key.lower() == "set-cookie":
                cookies_out.append(value)
        conn.close()
        return resp.status, simple, raw, cookies_out

    def merge(self, set_cookies):
        for raw in set_cookies:
            name, rest = raw.split("=", 1)
            value = rest.split(";", 1)[0]
            if "Max-Age=0" in raw or value == "":
                self.jar.pop(name, None)
            else:
                self.jar[name] = value

    def csrf_from(self, html):
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def login(self, password=PASSWORD, username="astron", ip="127.0.0.1"):
        status, _, body, cookies = self.request("GET", "/portal/login", headers={"X-Forwarded-For": ip})
        self.assertEqual(status, 200)
        self.merge(cookies)
        form = urlencode({"csrf": self.csrf_from(body.decode()), "username": username, "password": password})
        status, hdrs, body, cookies = self.request(
            "POST", "/portal/login", form, {"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": ip}, self.jar
        )
        self.merge(cookies)
        return status, hdrs, body, cookies

    def authed(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        if body is not None and "Content-Type" not in hdrs:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        return self.request(method, path, body, hdrs, self.jar)

    def ingest(self, dataset, data, key="test-ingest-key"):
        raw = json.dumps({"dataset": dataset, "data": data}).encode()
        return self.request("POST", "/api/portal/ingest", raw, {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "Content-Length": str(len(raw)),
        })

    def test_logged_out_pages_redirect_and_staff_routes_stay(self):
        for path in ("/portal", "/portal/day", "/portal/invoices", "/portal/hours", "/portal/purchases", "/portal/fuel", "/portal/dips", "/portal/hours.csv",
                     "/portal/products", "/portal/pricing", "/portal/till-prices", "/portal/departments", "/portal/kitchen",
                     "/portal/shifts", "/portal/commission", "/portal/notes", "/portal/stock", "/portal/exceptions", "/portal/pnl",
                     "/portal/week", "/portal/targets", "/portal/cogs", "/portal/labour", "/portal/recipes", "/portal/explorer"):
            status, hdrs, body, _ = self.request("GET", path, headers={"X-Staff-Pin": "9999"})
            self.assertEqual(status, 302, path)
            self.assertEqual(hdrs.get("Location"), "/portal/login")
            self.assertNotIn(b"167,270", body)
        status, _, body, _ = self.request("GET", "/api/portal/staff-hours")
        self.assertEqual(status, 401)
        self.assertNotIn(b"people", body)
        status, _, body, _ = self.request("GET", "/order")
        self.assertEqual(status, 200)
        self.assertIn(b"Silkwood Takeaway", body)
        status, _, body, _ = self.request("GET", "/api/day")
        self.assertEqual(status, 401)
        status, hdrs, _, _ = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertIn("payment=()", hdrs.get("Permissions-Policy", ""))
        sw = (ROOT / "static" / "sw.js").read_text()
        self.assertLess(sw.index("'/portal'"), sw.index("r.mode==='navigate'"))

    def test_login_cookie_ingest_and_pages(self):
        status, hdrs, body, cookies = self.login()
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/portal")
        session = next(c for c in cookies if c.startswith("silkwood_portal="))
        self.assertIn("HttpOnly", session)
        self.assertIn("SameSite=Lax", session)
        self.assertNotIn("Secure", session)
        self.assertIn("silkwood_portal", self.jar)
        for name, data in (
            ("sales", load("sales.json")),
            ("purchases", load("purchases.json")),
            ("fuel-commission", load("fuel-commission.json")),
            ("fuel-dips", load("fuel-dips.json")),
            ("insights", load("insights.json")),
            ("invoices", load("invoices.json")),
        ):
            code, _, raw, _ = self.ingest(name, data)
            self.assertEqual(code, 200, raw.decode()[:300])
            self.assertTrue(json.loads(raw)["ok"])
        # A second copy of the same day is an upsert, not a second row.
        code, _, raw, _ = self.ingest("insights", load("insights.json"))
        self.assertEqual(code, 200)
        c = server.db()
        n = c.execute("SELECT COUNT(*) AS n FROM portal_insights WHERE date='2026-11-10'").fetchone()["n"]
        oct_rows = portal.rows(c.execute("SELECT total FROM portal_sales_days WHERE date>='2026-10-01' AND date<='2026-10-31'"))
        c.close()
        self.assertEqual(n, 1)
        status, hdrs, body, _ = self.authed("GET", "/portal")
        html = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs["Content-Type"])
        self.assertIn("Data through 10 Nov 2026", html)
        self.assertIn("AI insights", html)
        self.assertIn("Through 10 Nov, fuel commission is ahead of the $9,500 pace", html)
        self.assertIn("Shop GP", html)
        self.assertIn("Fuel vs shop", html)
        self.assertIn("November 2026 · month-end projection", html)
        self.assertIn("$9,500.00", html)
        self.assertIn("Content-Security-Policy", hdrs)
        self.assertIn("noindex", hdrs.get("X-Robots-Tag", ""))
        status, _, body, _ = self.authed("GET", "/portal?period=lastmonth")
        last = body.decode()
        self.assertIn("November 2026 · month-end projection", last)
        self.assertIn(portal.money(sum(r["total"] or 0 for r in oct_rows)), last)
        status, _, body, _ = self.authed("GET", "/portal?period=custom&from=2026-11-01&to=2026-11-01")
        self.assertIn("1 completed sales day", body.decode())
        status, _, body, _ = self.authed("GET", "/portal/purchases")
        self.assertIn("Purchases by supplier", body.decode())
        self.assertIn("Tully Pies", body.decode())
        status, _, body, _ = self.authed("GET", "/portal/fuel")
        self.assertIn("Fuel commission", body.decode())
        self.assertIn("Commission ex GST", body.decode())
        status, _, body, _ = self.authed("GET", "/portal/dips")
        dips = body.decode()
        self.assertIn("Pump readings", dips)
        self.assertIn("Unleaded", dips)
        self.assertIn("10 Nov 2026", dips)
        status, _, body, _ = self.authed("GET", "/portal/invoices")
        invoices = body.decode()
        self.assertIn("Unpaid invoices", invoices)
        self.assertIn("Bega Dairy", invoices)
        self.assertIn('class="overdue"', invoices)
        self.assertIn('href="https://example.com/pay/bega/577803222"', invoices)
        self.assertIn('target="_blank"', invoices)
        self.assertIn("rel=\"noopener noreferrer\"", invoices)
        self.assertNotIn("Telstra", invoices)
        self.assertNotIn("4242", invoices)
        status, _, body, _ = self.authed("GET", "/api/day", headers={"X-Staff-Pin": ""})
        self.assertEqual(status, 401)
        status, hdrs, body, cookies = self.authed("POST", "/portal/logout", urlencode({"csrf": self.csrf_from(self.authed("GET", "/portal")[2].decode())}))
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/portal/login")
        self.merge(cookies)
        status, hdrs, _, _ = self.authed("GET", "/portal")
        self.assertEqual(status, 302)

    def test_ingest_auth_upsert_and_secrets(self):
        code, _, body, _ = self.ingest("sales", {"periods": []}, key="nope")
        self.assertEqual(code, 401)
        self.assertNotIn(b"nope", body)
        code, _, _, _ = self.request("POST", "/api/portal/ingest", b"{}", {"Content-Type": "application/json", "Cookie": "silkwood_portal=abc"})
        self.assertEqual(code, 401)
        os.environ["PORTAL_INGEST_KEY"] = ""
        try:
            code, _, body, _ = self.ingest("sales", load("sales.json"), key="")
            self.assertEqual(code, 503)
            self.assertNotIn(b"postgres", body.lower())
        finally:
            os.environ["PORTAL_INGEST_KEY"] = "test-ingest-key"
        code, _, body, _ = self.ingest("sales", {
            "asOf": "2026-08-02", "latestSalesDate": "2026-08-02",
            "periods": [{"daily": [
                {"date": "2026-08-01", "total": 10, "shop": 4, "fuel": 6, "gp": 1},
                {"date": "2026-08-02", "total": 20, "shop": 8, "fuel": 12, "gp": 2},
            ]}],
        })
        self.assertEqual(code, 200, body)
        code, _, body, _ = self.ingest("sales", {
            "asOf": "2026-08-03", "latestSalesDate": "2026-08-03",
            "periods": [{"daily": [
                {"date": "2026-08-02", "total": 21, "shop": 9, "fuel": 12, "gp": 2},
                {"date": "2026-08-03", "total": 5, "shop": 5, "fuel": 0, "gp": 1},
            ]}],
        })
        self.assertEqual(code, 200, body)
        c = server.db()
        got = {r["date"]: r["total"] for r in c.execute("SELECT date, total FROM portal_sales_days WHERE date LIKE '2026-08-%'")}
        c.close()
        self.assertEqual(got["2026-08-01"], 10)
        self.assertEqual(got["2026-08-02"], 21)
        self.assertEqual(got["2026-08-03"], 5)
        code, _, body, _ = self.ingest("invoices", {"date": "2026-11-11", "invoices": [{
            "supplier": "Card Co", "invoice_number": "1", "date": "2026-11-01", "due_date": "2026-11-08",
            "amount_due": 10, "status": "unpaid", "card_number": "4242424242424242",
        }]})
        self.assertEqual(code, 400)
        self.assertIn(b"card", body.lower())
        c = server.db()
        self.assertIsNone(c.execute("SELECT 1 FROM portal_invoices WHERE supplier='Card Co'").fetchone())
        c.close()
        code, _, _, _ = self.ingest("invoices", {"date": "2026-11-11", "invoices": [{
            "supplier": "Pan Co", "invoice_number": "4242424242424242", "date": "2026-11-01",
            "due_date": "2026-11-08", "amount_due": 10, "status": "unpaid",
        }]})
        self.assertEqual(code, 400)
        bad = self.ingest("insights", {"date": "2026-11-01", "headline": "<script>alert(1)</script>", "bullets": ["ok"]})
        self.assertEqual(bad[0], 200)
        self.login()
        html = self.authed("GET", "/portal")[2].decode()
        if "alert(1)" in html:
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        boxed = portal.insights_box({"date": "2026-11-01", "headline": "<script>alert(1)</script>", "source": "box", "bullet_list": ["ok"]})
        self.assertNotIn("<script>alert(1)</script>", boxed)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", boxed)

    def test_lockout_csrf_password_and_session_timeout(self):
        ip = "198.51.100.20"
        for _ in range(5):
            status, _, body, _ = self.login("wrong-password", ip=ip)
            self.assertEqual(status, 401)
            self.assertIn(b"not right", body)
        status, _, body, _ = self.login(PASSWORD, ip=ip)
        self.assertEqual(status, 429)
        self.assertIn(b"Too many attempts", body)
        status, _, _, _ = self.login(PASSWORD, ip="198.51.100.21")
        self.assertEqual(status, 302, "lockout is per network, so the owner can still sign in")
        self.login()
        status, _, body, _ = self.authed("POST", "/portal/logout", urlencode({"csrf": "nope"}))
        self.assertEqual(status, 403)
        status, _, _, _ = self.authed("GET", "/portal")
        self.assertEqual(status, 200)
        page = self.authed("GET", "/portal/password")[2].decode()
        csrf = self.csrf_from(page)
        bad = urlencode({"csrf": csrf, "current": "nope", "new": "a-new-password", "confirm": "a-new-password"})
        self.assertEqual(self.authed("POST", "/portal/password", bad)[0], 400)
        mismatch = urlencode({"csrf": csrf, "current": PASSWORD, "new": "a-new-password", "confirm": "other-password"})
        self.assertEqual(self.authed("POST", "/portal/password", mismatch)[0], 400)
        changed = urlencode({"csrf": csrf, "current": PASSWORD, "new": "a-new-password", "confirm": "a-new-password"})
        status, hdrs, _, _ = self.authed("POST", "/portal/password", changed)
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/portal/password?ok=1")
        self.jar = {}
        self.assertEqual(self.login(PASSWORD)[0], 401)
        self.assertEqual(self.login("a-new-password")[0], 302)
        # Env hash is unchanged, so a restart must not put the old password back.
        portal.bootstrap_admin()
        self.jar = {}
        self.assertEqual(self.login("a-new-password")[0], 302)
        self.jar = {}
        self.assertEqual(self.login("a-new-password")[0], 302)
        c = server.db()
        c.execute("UPDATE portal_sessions SET expires_at='2020-01-01 00:00:00'")
        c.commit(); c.close()
        status, hdrs, _, _ = self.authed("GET", "/portal/invoices")
        self.assertEqual(status, 302)
        self.assertEqual(hdrs.get("Location"), "/portal/login")

    def test_staff_hours_week_csv_and_read_api(self):
        self.login()
        c = server.db()
        c.execute(
            "INSERT INTO shifts(date,staff,area,start_at,end_at,hours) VALUES('2026-11-09','Ops Only','shop','2026-11-09 09:00:00','2026-11-09 17:00:00',8)"
        )
        c.commit(); c.close()
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        self.assertIn("Staff hours", page)
        self.assertIn("does not send hours to Xero", page)
        self.assertNotIn("Ops Only", page)
        csrf = self.csrf_from(page)
        week = "2026-11-09"

        def post(fields):
            fields = dict(fields)
            fields["csrf"] = csrf
            fields["week"] = week
            return self.authed("POST", "/portal/hours", urlencode(fields))

        self.assertEqual(post({"action": "save_shift", "person_id": "1", "work_date": "2026-11-09", "start_time": "09:00", "finish_time": "17:00", "break_minutes": "0"})[0], 400)
        status, hdrs, _, _ = post({"action": "add_staff", "name": "Alex"})
        self.assertEqual(status, 302, hdrs)
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        csrf = self.csrf_from(page)
        person = re.search(r'name="person_id" value="(\d+)"', page).group(1)
        status, _, body, _ = post({
            "action": "save_shift", "person_id": person, "work_date": "2026-11-10",
            "start_time": "22:00", "finish_time": "02:00", "break_minutes": "0", "notes": "=cmd",
        })
        self.assertEqual(status, 302, body)
        status, _, _, _ = post({
            "action": "save_shift", "person_id": person, "work_date": "2026-11-11",
            "start_time": "18:00", "finish_time": "02:30", "break_minutes": "30", "notes": "close",
        })
        self.assertEqual(status, 302)
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        self.assertIn("Grand total", page)
        self.assertIn('id="grand-total">12 h', page)
        self.assertIn("Weekend", page)
        self.assertIn("added Alex", page)
        self.assertIn("astron", page)
        shift_id = re.search(r'name="shift_id" value="(\d+)"', page).group(1)
        csrf = self.csrf_from(page)
        status, _, _, _ = post({
            "action": "save_shift", "shift_id": shift_id, "person_id": person, "work_date": "2026-11-10",
            "start_time": "21:00", "finish_time": "06:00", "break_minutes": "0", "notes": "=cmd",
        })
        self.assertEqual(status, 302)
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        self.assertIn("start 22:00 → 21:00", page)
        csrf = self.csrf_from(page)
        self.assertEqual(post({"action": "delete_shift", "shift_id": shift_id})[0], 302)
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        self.assertIn("deleted Alex", page)
        self.assertNotIn("<summary>Alex · 10 Nov 2026", page)
        self.assertIn('id="grand-total">8 h', page)
        status, hdrs, body, _ = self.authed("GET", "/portal/hours.csv?week=2026-11-09")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", hdrs["Content-Type"])
        self.assertIn("silkwood-hours-2026-11-09.csv", hdrs["Content-Disposition"])
        text = body.decode("utf-8-sig")
        self.assertIn("Alex", text)
        self.assertIn("18:00", text)
        self.assertIn("close", text)
        self.assertIn("8.00", text)
        holiday = self.authed("GET", "/portal/hours?week=2026-05-04")[2].decode()
        self.assertIn("Labour Day", holiday)
        anzac = self.authed("GET", "/portal/hours?week=2026-04-20")[2].decode()
        self.assertIn("Anzac Day", anzac)
        code, _, body, _ = self.request("GET", "/api/portal/staff-hours?week=2026-11-11", headers={"Authorization": "Bearer test-ingest-key"})
        payload = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["week"], "2026-11-09")
        self.assertEqual(payload["timezone"], "Australia/Brisbane")
        self.assertIn("Nothing is sent to Xero", payload["note"])
        self.assertEqual(payload["grandTotal"], 8)
        self.assertTrue(payload["days"][5]["weekend"])
        self.assertIsNone(payload["days"][0]["publicHoliday"])
        code, _, _, _ = self.request("GET", "/api/portal/staff-hours?week=2026-11-09", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(code, 401)
        code, _, _, _ = self.request("GET", "/portal/hours.csv?week=2026-11-09", headers={"Authorization": "Bearer test-ingest-key"})
        self.assertEqual(code, 302)
        code, _, body, _ = self.authed("GET", "/api/portal/staff-hours?week=2026-04-25")
        holiday_days = {d["date"]: d["publicHoliday"] for d in json.loads(body)["days"]}
        self.assertEqual(holiday_days["2026-04-25"], "Anzac Day")
        # No payroll endpoint exists.
        self.assertEqual(self.authed("POST", "/api/portal/payroll", "{}")[0], 404)

    def test_pay_rates_wages_and_contractors(self):
        from decimal import Decimal, ROUND_HALF_UP
        self.assertEqual(portal.pay_kind("2026-11-09", "06:00"), "ordinary")
        self.assertEqual(portal.pay_kind("2026-11-14", "08:00"), "saturday")
        self.assertEqual(portal.pay_kind("2026-11-15", "09:00"), "sunday")
        self.assertEqual(portal.pay_kind("2026-04-25", "09:00"), "publicHoliday")
        self.assertEqual(portal.pay_kind("2026-05-04", "09:00"), "publicHoliday")
        self.assertEqual(portal.pay_kind("2026-12-24", "17:00"), "ordinary")
        self.assertEqual(portal.pay_kind("2026-12-24", "18:00"), "publicHoliday")
        sample = portal.shift_wage(7.5, {"ordinary": "31.25", "superRate": "0.12"}, "ordinary")
        self.assertEqual(sample["excl"], Decimal("234.38"))
        self.assertEqual(sample["incl"], Decimal("262.51"))
        sales = portal.till_sales_ex_gst([
            {"shop": "6804.47", "fuel": "6159.77", "total": "12964.24"},
            {"shop": "6941.08", "fuel": "8759.49", "total": "15700.57"},
        ])
        self.assertEqual(sales["total_ex"], Decimal("26058.91"))
        self.assertEqual(sales["total_inc"], Decimal("28664.81"))

        self.login()
        # Lock the two till days this overview week uses, in case another test changed them.
        self.assertEqual(self.ingest("sales", {"asOf": "2026-11-11", "latestSalesDate": "2026-11-11", "periods": [{"daily": [
            {"date": "2026-11-09", "total": 12964.24, "shop": 6804.47, "fuel": 6159.77, "gp": 1},
            {"date": "2026-11-10", "total": 15700.57, "shop": 6941.08, "fuel": 8759.49, "gp": 1},
        ]}]})[0], 200)
        page = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        csrf = self.csrf_from(page)

        def post(fields, week="2026-11-09"):
            fields = dict(fields)
            fields["csrf"] = csrf
            fields["week"] = week
            return self.authed("POST", "/portal/hours", urlencode(fields))

        def refresh(week="2026-11-09"):
            nonlocal csrf
            html = self.authed("GET", f"/portal/hours?week={week}")[2].decode()
            csrf = self.csrf_from(html)
            return html

        self.assertEqual(post({"action": "add_staff", "name": "Alex"})[0], 302)
        page = refresh()
        alex = re.search(r'name="person_id" value="(\d+)"', page).group(1)
        self.assertEqual(post({"action": "add_staff", "name": "Sam"})[0], 302)
        page = refresh()
        ids = re.findall(r'name="person_id" value="(\d+)"', page)
        sam = [i for i in ids if i != alex][0]
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-11-09",
            "start_time": "06:00", "finish_time": "14:30", "break_minutes": "30",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-11-14",
            "start_time": "08:00", "finish_time": "13:00", "break_minutes": "0",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_shift", "person_id": sam, "work_date": "2026-11-11",
            "start_time": "09:00", "finish_time": "17:00", "break_minutes": "30",
        })[0], 302)
        page = refresh()
        self.assertIn('id="grand-total">20.5 h', page)
        self.assertIn("No rate yet", page)
        self.assertIn("No pay rates yet", page)
        home = self.authed("GET", "/portal")[2].decode()
        week = home.split('id="wages-week"', 1)[1].split('id="wages-month"', 1)[0]
        self.assertIn("<b>—</b>", week)
        self.assertIn("No pay rates yet", week)
        self.assertNotIn("3.0%", week)

        denied = self.ingest("pay-rates", {"employees": []}, key="nope")
        self.assertEqual(denied[0], 401)
        bad_super = self.ingest("pay-rates", {"employees": [{
            "name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 12,
        }]})
        self.assertEqual(bad_super[0], 400)
        self.assertIn(b"0.12", bad_super[2])
        dup = self.ingest("pay-rates", {"employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
            {"name": "alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
        ]})
        self.assertEqual(dup[0], 400)
        card = self.ingest("pay-rates", {"employees": [{
            "name": "Alex 4242424242424242", "ordinary": 32, "saturday": 48, "sunday": 64,
            "publicHoliday": 80, "superRate": 0.12,
        }]})
        self.assertEqual(card[0], 400)

        rates = {"asOf": "2026-11-11", "employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
            {"name": "sam", "ordinary": 30, "saturday": 45, "sunday": 60, "publicHoliday": 75, "superRate": 0.12},
        ]}
        code, _, raw, _ = self.ingest("pay-rates", rates)
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["employees"], 2)
        # Re-posting replaces the list. Sam drops out, then both come back.
        only_alex = {"asOf": "2026-11-11", "employees": rates["employees"][:1]}
        self.assertEqual(self.ingest("pay-rates", only_alex)[0], 200)
        page = refresh()
        self.assertIn("No rate yet for Sam (7.5 h)", page)
        self.assertIn("$256.00 excl", page)
        self.assertNotIn("$225.00 excl", page)
        self.assertEqual(self.ingest("pay-rates", rates)[0], 200)

        page = refresh()
        self.assertIn("$256.00 excl", page)
        self.assertIn("$286.72 incl", page)
        self.assertIn("$240.00 excl", page)
        self.assertIn("Saturday", page)
        self.assertIn("Weekday $32.00/h", page)
        self.assertIn("Weekday $30.00/h", page)
        self.assertIn("$225.00 excl", page)
        self.assertIn("$252.00 incl", page)
        self.assertIn('id="employee-wages-excl">$721.00', page)
        self.assertIn('id="employee-wages-incl">$807.52', page)
        self.assertIn("incl. 12% super", page)
        self.assertNotIn("No rate yet", page)

        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-11",
            "pay_style": "hourly", "hours": "4", "hourly_rate": "40",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-14",
            "pay_style": "hourly", "hours": "2",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Riley", "work_date": "2026-11-10",
            "pay_style": "flat", "flat_amount": "90",
        })[0], 302)
        page = refresh()
        self.assertIn('id="contractor-wages-cost">$330.00', page)
        self.assertIn('id="combined-wages-excl">$1,051.00', page)
        self.assertIn('id="combined-wages-incl">$1,137.52', page)
        self.assertIn(">Contract<", page)
        self.assertIn("Pat", page)
        self.assertIn("4 h × $40.00/h", page)
        self.assertIn("2 h × $40.00/h", page)
        self.assertIn("Flat $90.00", page)
        self.assertIn("no super", page)
        self.assertIn('id="grand-total">20.5 h', page)
        self.assertIn("not in the hours CSV", page)

        home = self.authed("GET", "/portal")[2].decode()
        self.assertIn('id="wages-vs-sales"', home)
        self.assertIn("divided by 1.1", home)
        self.assertIn("excl. GST", home)
        week = home.split('id="wages-week"', 1)[1].split('id="wages-month"', 1)[0]
        month = home.split('id="wages-month"', 1)[1].split("</section>", 1)[0]
        self.assertIn("<b>3.0%</b>", week)
        self.assertIn("$788.72", week)
        self.assertIn("$28,664.81", week)
        self.assertIn("$26,058.91", week)
        self.assertIn("inc GST", week)
        c = server.db()
        month_rows = c.execute(
            "SELECT shop, fuel, total FROM portal_sales_days WHERE date>='2026-11-01' AND date<='2026-11-11'"
        ).fetchall()
        c.close()
        shop = sum((Decimal(str(r["shop"] or 0)) for r in month_rows), Decimal(0))
        fuel = sum((Decimal(str(r["fuel"] or 0)) for r in month_rows), Decimal(0))
        month_ex = (shop / Decimal("1.1")).quantize(Decimal("0.01"), ROUND_HALF_UP)
        month_ex += (fuel / Decimal("1.1")).quantize(Decimal("0.01"), ROUND_HALF_UP)
        month_pct = (Decimal("788.72") / month_ex * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        self.assertIn(f"<b>{month_pct}%</b>", month)
        self.assertIn("First of the month through today", month)

        logged_out = self.request("GET", "/portal")
        self.assertEqual(logged_out[0], 302)
        self.assertNotIn(b"788.72", logged_out[2])
        self.assertNotIn(b"pay-rates", logged_out[2].lower())
        code, _, body, _ = self.request(
            "GET", "/api/portal/staff-hours?week=2026-11-09",
            headers={"Authorization": "Bearer test-ingest-key"},
        )
        payload = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["grandTotal"], 20.5)
        raw_api = body.decode()
        self.assertNotIn("Pat", raw_api)
        self.assertNotIn("Riley", raw_api)
        self.assertNotIn("32.00", raw_api)
        self.assertNotIn("superRate", raw_api)
        self.assertNotIn("contract", raw_api.lower())
        status, _, csv_body, _ = self.authed("GET", "/portal/hours.csv?week=2026-11-09")
        self.assertEqual(status, 200)
        csv_text = csv_body.decode("utf-8-sig")
        self.assertIn("Alex", csv_text)
        self.assertIn("Sam", csv_text)
        self.assertNotIn("Pat", csv_text)
        self.assertNotIn("Riley", csv_text)
        self.assertNotIn("32.00", csv_text)
        self.assertNotIn("90.00", csv_text)

        self.assertEqual(post({"action": "add_staff", "name": "Jo"})[0], 302)
        page = refresh()
        ids = re.findall(r'name="person_id" value="(\d+)"', page)
        jo = [i for i in ids if i not in (alex, sam)][0]
        self.assertEqual(post({
            "action": "save_shift", "person_id": jo, "work_date": "2026-11-11",
            "start_time": "12:00", "finish_time": "16:00", "break_minutes": "0",
        })[0], 302)
        page = refresh()
        self.assertIn("No rate yet for Jo (4 h)", page)
        self.assertIn('id="employee-wages-excl">$721.00', page)
        home = self.authed("GET", "/portal")[2].decode()
        week = home.split('id="wages-week"', 1)[1].split('id="wages-month"', 1)[0]
        self.assertIn("<b>—</b>", week)
        self.assertIn("No rate yet for Jo", week)
        self.assertNotIn("<b>3.0%</b>", week)
        code, _, body, _ = self.request(
            "GET", "/api/portal/staff-hours?week=2026-11-09",
            headers={"Authorization": "Bearer test-ingest-key"},
        )
        self.assertEqual(code, 200)
        self.assertIn("Jo", body.decode())
        self.assertNotIn("32.00", body.decode())
        self.assertNotIn("Pat", body.decode())

        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-05-04",
            "start_time": "09:00", "finish_time": "17:00", "break_minutes": "0",
        }, week="2026-05-04")[0], 302)
        holiday = refresh("2026-05-04")
        self.assertIn("Public holiday $80.00/h", holiday)
        self.assertIn("$640.00 excl", holiday)
        self.assertIn("$716.80 incl", holiday)
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-04-25",
            "start_time": "09:00", "finish_time": "17:00", "break_minutes": "0",
        }, week="2026-04-20")[0], 302)
        anzac = refresh("2026-04-20")
        self.assertIn("Public holiday $80.00/h", anzac)
        self.assertNotIn("Saturday $48.00/h", anzac)
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-12-24",
            "start_time": "09:00", "finish_time": "13:00", "break_minutes": "0",
        }, week="2026-12-21")[0], 302)
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-12-24",
            "start_time": "18:00", "finish_time": "22:00", "break_minutes": "0",
        }, week="2026-12-21")[0], 302)
        eve = refresh("2026-12-21")
        self.assertIn("Weekday $32.00/h", eve)
        self.assertIn("$128.00 excl", eve)
        self.assertIn("Public holiday $80.00/h", eve)
        self.assertIn("$320.00 excl", eve)

    def test_contract_days_and_name_breakdown(self):
        self.login()

        def post(fields, week="2026-11-09"):
            page = self.authed("GET", f"/portal/hours?week={week}")[2].decode()
            fields = dict(fields)
            fields["csrf"] = self.csrf_from(page)
            fields["week"] = week
            return self.authed("POST", "/portal/hours", urlencode(fields))

        def show(week="2026-11-09"):
            return self.authed("GET", f"/portal/hours?week={week}")[2].decode()

        self.assertEqual(post({"action": "add_staff", "name": "Alex"})[0], 302)
        page = show()
        alex = re.search(r'name="person_id" value="(\d+)"', page).group(1)
        self.assertEqual(post({
            "action": "save_shift", "person_id": alex, "work_date": "2026-11-09",
            "start_time": "06:00", "finish_time": "14:30", "break_minutes": "30",
        })[0], 302)
        self.assertEqual(self.ingest("pay-rates", {"asOf": "2026-11-11", "employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
        ]})[0], 200)
        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-11",
            "pay_style": "hourly", "hours": "4", "hourly_rate": "40",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-14",
            "pay_style": "hourly", "hours": "2",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Riley", "work_date": "2026-11-10",
            "pay_style": "flat", "flat_amount": "90",
        })[0], 302)
        page = show()
        self.assertIn("<h2>Pay run</h2>", page)
        self.assertIn('id="contract-week"', page)
        self.assertIn('id="contract-grand-total">6 h', page)
        self.assertIn('id="contractor-wages-cost">$330.00', page)
        self.assertIn('id="grand-total">8 h', page)
        self.assertIn("not in the hours CSV", page)
        alex_id = re.search(r'for="open-pay-(\d+)">Alex<span', page).group(1)
        pay_row = page.split(f'id="wage-person-{alex_id}"', 1)[1].split("</tr>", 1)[0]
        self.assertNotIn("day-input", pay_row)
        pay_break = page.split(f'id="pay-{alex_id}-break"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Mon 9 Nov 2026", pay_break)
        self.assertIn("8 h", pay_break)
        self.assertIn("Weekday $32.00/h", pay_break)
        self.assertIn("$256.00 excl · $286.72 incl super", pay_break)
        self.assertIn(">Total<", pay_break)
        self.assertIn('id="pay-card-%s"' % alex_id, page)
        pat = re.search(r'for="open-contract-(\d+)">Pat<span', page).group(1)
        riley = re.search(r'for="open-contract-(\d+)">Riley<span', page).group(1)
        wed = page.split(f'id="contract-cell-{pat}-2026-11-11"', 1)[1].split("</td>", 1)[0]
        self.assertIn('data-entry="hourly"', wed)
        self.assertIn('value="4.00"', wed)
        self.assertIn("$160.00 · no super", wed)
        sat = page.split(f'id="contract-cell-{pat}-2026-11-14"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="2.00"', sat)
        self.assertIn("$80.00 · no super", sat)
        flat = page.split(f'id="contract-cell-{riley}-2026-11-10"', 1)[1].split("</td>", 1)[0]
        self.assertIn('data-entry="flat"', flat)
        self.assertIn("Flat $90.00", flat)
        self.assertNotIn('name="hours_', flat)
        pat_break = page.split(f'id="contract-{pat}-break"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Wed 11 Nov 2026", pat_break)
        self.assertIn("$40.00/h", pat_break)
        self.assertIn("$160.00 · no super", pat_break)
        self.assertIn("6 h", pat_break)
        self.assertIn("$240.00 · no super", pat_break)
        self.assertIn('id="contract-card-%s"' % pat, page)
        self.assertIn('id="contract-days-add"', page)

        self.assertEqual(post({
            "action": "save_contract_days", "contractor_id": pat, "hourly_rate": "40",
            "hours_2026-11-11": "5",
        })[0], 302)
        page = show()
        wed = page.split(f'id="contract-cell-{pat}-2026-11-11"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="5.00"', wed)
        self.assertIn("$200.00 · no super", wed)
        self.assertIn('value="2.00"', page.split(f'id="contract-cell-{pat}-2026-11-14"', 1)[1].split("</td>", 1)[0])
        self.assertIn('id="contractor-wages-cost">$370.00', page)

        self.assertEqual(post({
            "action": "save_contract_days", "contractor_id": pat,
            "hours_2026-11-09": "3",
        })[0], 302)
        page = show()
        mon = page.split(f'id="contract-cell-{pat}-2026-11-09"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="3.00"', mon)
        self.assertIn("$120.00 · no super", mon)
        self.assertIn('id="contractor-wages-cost">$490.00', page)
        self.assertIn('id="contract-grand-total">10 h', page)

        self.assertEqual(post({
            "action": "save_contract_days", "contractor_id": pat, "hours_2026-11-14": "",
        })[0], 302)
        page = show()
        sat = page.split(f'id="contract-cell-{pat}-2026-11-14"', 1)[1].split("</td>", 1)[0]
        self.assertIn('data-entry="empty"', sat)
        self.assertNotIn('value="2.00"', sat)
        self.assertIn('id="contractor-wages-cost">$410.00', page)

        self.assertEqual(post({
            "action": "save_contract_days", "name": "Samira", "hourly_rate": "25",
            "hours_2026-11-12": "3", "hours_2026-11-13": "1.5",
        })[0], 302)
        page = show()
        samira = re.search(r'for="open-contract-(\d+)">Samira<span', page).group(1)
        self.assertIn('value="25.00" aria-label="Samira hourly rate"', page)
        thu = page.split(f'id="contract-cell-{samira}-2026-11-12"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="3.00"', thu)
        self.assertIn("$75.00 · no super", thu)
        fri = page.split(f'id="contract-cell-{samira}-2026-11-13"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="1.50"', fri)
        self.assertIn("$37.50 · no super", fri)
        self.assertIn('id="contractor-wages-cost">$522.50', page)

        self.assertEqual(post({
            "action": "save_contract_days", "contractor_id": pat, "hourly_rate": "",
            "hours_2026-11-16": "2",
        }, week="2026-11-16")[0], 302)
        later = show("2026-11-16")
        later_mon = later.split(f'id="contract-cell-{pat}-2026-11-16"', 1)[1].split("</td>", 1)[0]
        self.assertIn('value="2.00"', later_mon)
        self.assertIn("$80.00 · no super", later_mon)
        self.assertIn('value="40.00" aria-label="Pat hourly rate"', later)
        self.assertIn('id="contractor-wages-cost">$80.00', later)

        refused = post({
            "action": "save_contract_days", "contractor_id": riley, "hourly_rate": "40",
            "hours_2026-11-10": "5",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("Tue 10 Nov 2026 has a flat amount", refused[2].decode())
        c = server.db()
        flat_row = c.execute(
            "SELECT flat_amount, cost FROM portal_contract_entries e JOIN portal_contractors k ON k.id=e.contractor_id WHERE k.name='Riley'"
        ).fetchone()
        self.assertEqual(flat_row["cost"], 90)
        before = c.execute("SELECT COUNT(*) AS n FROM portal_contract_entries").fetchone()["n"]
        c.close()

        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-09",
            "pay_style": "hourly", "hours": "1", "hourly_rate": "40",
        })[0], 302)
        mixed = post({
            "action": "save_contract_days", "contractor_id": pat, "hours_2026-11-09": "8",
        })
        self.assertEqual(mixed[0], 400)
        self.assertIn("more than one entry", mixed[2].decode())
        c = server.db()
        monday_rows = c.execute(
            """SELECT hours FROM portal_contract_entries e
               JOIN portal_contractors k ON k.id=e.contractor_id
               WHERE k.name='Pat' AND e.work_date='2026-11-09' ORDER BY e.id"""
        ).fetchall()
        self.assertEqual([row["hours"] for row in monday_rows], [3, 1])
        self.assertEqual(self.ingest("pay-rates", {"asOf": "2026-11-12", "employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
        ]})[0], 200)
        self.assertEqual(self.ingest("sales", {"asOf": "2026-11-12", "latestSalesDate": "2026-11-12", "periods": [{"daily": [
            {"date": "2026-11-12", "total": 10, "shop": 4, "fuel": 6, "gp": 1},
        ]}]})[0], 200)
        after = c.execute("SELECT COUNT(*) AS n FROM portal_contract_entries").fetchone()["n"]
        names = [row["name"] for row in c.execute("SELECT name FROM portal_contractors ORDER BY name").fetchall()]
        c.execute("DELETE FROM portal_sales_days WHERE date='2026-11-12'")
        c.commit()
        c.close()
        self.assertEqual(before + 1, after)
        self.assertEqual(names, ["Pat", "Riley", "Samira"])

        code, _, body, _ = self.request(
            "GET", "/api/portal/staff-hours?week=2026-11-09",
            headers={"Authorization": "Bearer test-ingest-key"},
        )
        self.assertEqual(code, 200)
        raw = body.decode().lower()
        self.assertIn("alex", raw)
        self.assertNotIn("pat", raw)
        self.assertNotIn("samira", raw)
        self.assertNotIn("riley", raw)
        self.assertNotIn("contract", raw)
        self.assertNotIn("40.00", raw)
        csv_text = self.authed("GET", "/portal/hours.csv?week=2026-11-09")[2].decode("utf-8-sig")
        self.assertIn("Alex", csv_text)
        self.assertNotIn("Pat", csv_text)
        self.assertNotIn("Samira", csv_text)
        self.assertNotIn("Riley", csv_text)
        self.assertNotIn("90.00", csv_text)

    def test_contract_week_paid_or_pending(self):
        self.login()

        def post(fields, week="2026-11-09"):
            page = self.authed("GET", f"/portal/hours?week={week}")[2].decode()
            fields = dict(fields)
            fields["csrf"] = self.csrf_from(page)
            fields["week"] = week
            return self.authed("POST", "/portal/hours", urlencode(fields))

        def show(week="2026-11-09"):
            return self.authed("GET", f"/portal/hours?week={week}")[2].decode()

        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-11",
            "pay_style": "hourly", "hours": "4", "hourly_rate": "40",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Pat", "work_date": "2026-11-14",
            "pay_style": "hourly", "hours": "2",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract", "name": "Riley", "work_date": "2026-11-10",
            "pay_style": "flat", "flat_amount": "90",
        })[0], 302)
        self.assertEqual(post({
            "action": "save_contract_days", "name": "Ned", "hourly_rate": "30",
            "hours_2026-11-09": "1",
        })[0], 302)
        page = show()
        ned = re.search(r'for="open-contract-(\d+)">Ned<span', page).group(1)
        self.assertEqual(post({
            "action": "save_contract_days", "contractor_id": ned, "hours_2026-11-09": "",
        })[0], 302)
        page = show()
        pat = re.search(r'for="open-contract-(\d+)">Pat<span', page).group(1)
        riley = re.search(r'for="open-contract-(\d+)">Riley<span', page).group(1)
        self.assertIn('id="contractor-wages-cost">$330.00', page)
        self.assertIn('id="contractor-pay-pending">2 pending · $330.00', page)
        self.assertIn("still not marked paid", page)
        self.assertIn("does not pay the contractor", page)
        self.assertIn("does not send anything to Xero", page)
        self.assertIn("Nightly ingest does not change it", page)
        pat_row = page.split(f'id="contract-person-{pat}"', 1)[1].split("</tr>", 1)[0]
        riley_row = page.split(f'id="contract-person-{riley}"', 1)[1].split("</tr>", 1)[0]
        ned_row = page.split(f'id="contract-person-{ned}"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('class="pill warn">Pending</span>', pat_row)
        self.assertIn('class="pill warn">Pending</span>', riley_row)
        self.assertIn('class="pill warn">Pending</span>', ned_row)
        pat_panel = page.split(f'id="contract-{pat}-break"', 1)[1].split("</tr>", 1)[0]
        riley_panel = page.split(f'id="contract-{riley}-break"', 1)[1].split("</tr>", 1)[0]
        ned_panel = page.split(f'id="contract-{ned}-break"', 1)[1].split("</tr>", 1)[0]
        pat_card = page.split(f'id="contract-card-{pat}"', 1)[1].split("</article>", 1)[0]
        self.assertIn('value="240.00" autocomplete="off" aria-label="Pat amount paid"', pat_panel)
        self.assertIn('value="90.00" autocomplete="off" aria-label="Riley amount paid"', riley_panel)
        self.assertIn('value="" autocomplete="off" aria-label="Ned amount paid"', ned_panel)
        self.assertIn('name="pay_status"', pat_card)
        self.assertIn('Save payment', pat_card)
        self.assertIn('id="contract-pay-card-%s"' % pat, page)
        self.assertIn(">Card<", page)
        self.assertIn(">Cash<", page)
        self.assertIn(">Bank transfer<", page)
        self.assertNotIn(">Direct debit<", page.split('id="contract-hours"', 1)[1])
        self.assertIn('id="contract-grand-total">6 h', page)

        def pay_count():
            c = server.db()
            n = c.execute("SELECT COUNT(*) AS n FROM portal_contract_payments").fetchone()["n"]
            c.close()
            return n

        self.assertEqual(pay_count(), 0)
        refused = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-11", "method": "Direct debit", "amount": "240",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("Choose Card, Cash, or Bank transfer.", refused[2].decode())
        refused = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-12", "method": "Cash", "amount": "240",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("Payment date must be from 2024 through today", refused[2].decode())
        refused = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-11", "method": "Cash", "amount": "240",
            "note": "card 4242424242424242",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("Note cannot include a card number.", refused[2].decode())
        refused = post({
            "action": "save_contract_payment", "contractor_id": "999999", "pay_status": "pending",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("That contractor was not found.", refused[2].decode())
        refused = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "void",
            "paid_on": "2026-11-11", "method": "Cash",
        })
        self.assertEqual(refused[0], 400)
        self.assertIn("Choose Pending or Paid.", refused[2].decode())
        self.assertEqual(pay_count(), 0)
        c = server.db()
        costs = [row["cost"] for row in c.execute(
            "SELECT cost FROM portal_contract_entries ORDER BY cost"
        ).fetchall()]
        c.close()
        self.assertEqual(costs, [80, 90, 160])

        saved = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-11", "method": "Cash", "amount": "", "note": "till cash",
        })
        self.assertEqual(saved[0], 302)
        self.assertIn("ok=pay", saved[1].get("Location", ""))
        page = self.authed("GET", saved[1]["Location"])[2].decode()
        self.assertIn("Nothing was paid and nothing was sent to Xero.", page)
        self.assertIn('id="contractor-wages-cost">$330.00', page)
        self.assertIn('id="contractor-pay-pending">1 pending · $90.00', page)
        self.assertIn('id="contract-grand-total">6 h', page)
        pat_row = page.split(f'id="contract-person-{pat}"', 1)[1].split("</tr>", 1)[0]
        pat_panel = page.split(f'id="contract-{pat}-break"', 1)[1].split("</tr>", 1)[0]
        pat_card = page.split(f'id="contract-card-{pat}"', 1)[1].split("</article>", 1)[0]
        self.assertIn('class="pill ok">Paid</span>', pat_row)
        self.assertIn("11 Nov 2026 · $240.00 · Cash", pat_row)
        self.assertNotIn('name="pay_status"', pat_row)
        self.assertIn('value="paid" selected', pat_panel)
        self.assertIn('value="till cash"', pat_panel)
        self.assertIn('value="paid" selected', pat_card)
        self.assertIn('value="till cash"', pat_card)
        riley_row = page.split(f'id="contract-person-{riley}"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('class="pill warn">Pending</span>', riley_row)
        self.assertNotIn('class="pill ok"', riley_row)
        c = server.db()
        row = c.execute("SELECT * FROM portal_contract_payments").fetchone()
        self.assertEqual(row["contractor_id"], int(pat))
        self.assertEqual(row["week_start"], "2026-11-09")
        self.assertEqual(row["status"], "paid")
        self.assertEqual(row["method"], "Cash")
        self.assertEqual(row["paid_on"], "2026-11-11")
        self.assertEqual(row["amount"], 240)
        self.assertEqual(row["note"], "till cash")
        self.assertEqual(row["created_by"], "astron")
        audits = c.execute(
            "SELECT action FROM portal_roster_audit WHERE action='mark_contract_paid'"
        ).fetchall()
        c.close()
        self.assertEqual(len(audits), 1)
        self.assertIn("marked Pat paid $240.00 by Cash on 11 Nov 2026 for the week of 9 Nov 2026", page)

        again = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-11", "method": "Cash", "amount": "240.00", "note": "till cash",
        })
        self.assertEqual(again[0], 302)
        c = server.db()
        self.assertEqual(c.execute(
            "SELECT COUNT(*) AS n FROM portal_roster_audit WHERE action='mark_contract_paid'"
        ).fetchone()["n"], 1)
        c.close()

        other = show("2026-11-02")
        self.assertIn('id="contractor-pay-pending">0 pending · $0.00', other)
        other_pat = other.split(f'id="contract-person-{pat}"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('class="pill warn">Pending</span>', other_pat)
        self.assertNotIn("till cash", other_pat)

        updated = post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "paid",
            "paid_on": "2026-11-10", "method": "Bank transfer", "amount": "200", "note": "part",
        })
        self.assertEqual(updated[0], 302)
        c = server.db()
        row = c.execute("SELECT method, paid_on, amount, note FROM portal_contract_payments").fetchone()
        self.assertEqual(row["method"], "Bank transfer")
        self.assertEqual(row["paid_on"], "2026-11-10")
        self.assertEqual(row["amount"], 200)
        self.assertEqual(row["note"], "part")
        kept = (
            row["method"], row["paid_on"], row["amount"], row["note"],
        )
        c.close()
        self.assertEqual(self.ingest("pay-rates", {"asOf": "2026-11-11", "employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
        ]})[0], 200)
        self.assertEqual(self.ingest("sales", {"asOf": "2026-11-12", "latestSalesDate": "2026-11-12", "periods": [{"daily": [
            {"date": "2026-11-27", "total": 10, "shop": 4, "fuel": 6, "gp": 1},
        ]}]})[0], 200)
        self.assertEqual(self.ingest("invoices", {"date": "2026-11-11", "invoices": [{
            "supplier": "Pay Test Co", "invoice_number": "PT-1", "date": "2026-11-01",
            "due_date": "2026-11-20", "amount_due": 12, "status": "unpaid",
        }]})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-11", "accounts": [{
            "section": "Less Operating Expenses", "accountName": "Wages and Salaries",
            "accountId": "contract-pay-test", "amount": 10,
        }]})[0], 200)
        c = server.db()
        row = c.execute("SELECT method, paid_on, amount, note FROM portal_contract_payments").fetchone()
        self.assertEqual((row["method"], row["paid_on"], row["amount"], row["note"]), kept)
        self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM portal_contract_entries").fetchone()["n"], 3)
        c.execute("DELETE FROM portal_sales_days WHERE date='2026-11-27'")
        c.execute("DELETE FROM portal_invoices WHERE supplier='Pay Test Co'")
        c.commit()
        c.close()
        page = show()
        self.assertIn('id="contractor-pay-pending">1 pending · $90.00', page)
        self.assertIn('id="contractor-wages-cost">$330.00', page)
        self.assertIn("10 Nov 2026 · $200.00 · Bank transfer", page)

        code, _, body, _ = self.request(
            "GET", "/api/portal/staff-hours?week=2026-11-09",
            headers={"Authorization": "Bearer test-ingest-key"},
        )
        self.assertEqual(code, 200)
        raw = body.decode()
        self.assertNotIn("Pat", raw)
        self.assertNotIn("Riley", raw)
        self.assertNotIn("Bank transfer", raw)
        self.assertNotIn("till cash", raw)
        self.assertNotIn("part", raw)
        csv_text = self.authed("GET", "/portal/hours.csv?week=2026-11-09")[2].decode("utf-8-sig")
        self.assertNotIn("Pat", csv_text)
        self.assertNotIn("Riley", csv_text)
        self.assertNotIn("200.00", csv_text)
        self.assertEqual(self.authed("POST", "/api/portal/contract-payments", "{}")[0], 404)
        logged_out = self.request("POST", "/portal/hours", urlencode({
            "action": "save_contract_payment", "contractor_id": pat, "week": "2026-11-09",
            "pay_status": "pending",
        }), {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(logged_out[0], 302)
        self.assertEqual(logged_out[1].get("Location"), "/portal/login")
        page = show()
        csrf = self.csrf_from(page)
        bad = self.authed("POST", "/portal/hours", urlencode({
            "csrf": "not-the-token", "week": "2026-11-09", "action": "save_contract_payment",
            "contractor_id": pat, "pay_status": "pending",
        }))
        self.assertEqual(bad[0], 403)
        c = server.db()
        self.assertEqual(c.execute("SELECT amount FROM portal_contract_payments").fetchone()["amount"], 200)
        c.close()

        self.assertEqual(post({
            "action": "save_contract_payment", "contractor_id": pat, "pay_status": "pending",
        })[0], 302)
        page = show()
        self.assertIn('id="contractor-pay-pending">2 pending · $330.00', page)
        pat_row = page.split(f'id="contract-person-{pat}"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('class="pill warn">Pending</span>', pat_row)
        self.assertNotIn("10 Nov 2026 · $200.00 · Bank transfer", pat_row)
        pat_panel = page.split(f'id="contract-{pat}-break"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('value="pending" selected', pat_panel)
        self.assertIn("marked Pat pending for the week of 9 Nov 2026", page)
        self.assertEqual(pay_count(), 0)
        self.assertIn('id="contractor-wages-cost">$330.00', page)

    def test_optional_insight_generator_stays_off(self):
        tiny = {"asOf": "2026-07-02", "latestSalesDate": "2026-07-02", "periods": [{"daily": [
            {"date": "2026-07-02", "total": 10, "shop": 4, "fuel": 6, "gp": 1}
        ]}]}
        self.assertEqual(self.ingest("sales", tiny)[0], 200)
        c = server.db()
        self.assertIsNone(c.execute("SELECT 1 FROM portal_insights WHERE date='2026-07-02'").fetchone())
        c.close()
        os.environ["PORTAL_INSIGHTS_GENERATE"] = "1"
        self.ingest("insights", {"date": "2026-07-02", "headline": "From the shop computer", "bullets": ["Keep this."]})
        self.ingest("sales", tiny)
        c = server.db()
        row = c.execute("SELECT headline, source FROM portal_insights WHERE date='2026-07-02'").fetchone()
        c.close()
        self.assertEqual(row["headline"], "From the shop computer")
        self.assertEqual(row["source"], "box")
        os.environ["PORTAL_INSIGHTS_GENERATE"] = "1"
        self.assertEqual(self.ingest("sales", {"asOf": "2026-07-03", "latestSalesDate": "2026-07-03", "periods": [{"daily": [
            {"date": "2026-07-03", "total": 12, "shop": 5, "fuel": 7, "gp": 2}
        ]}]})[0], 200)
        c = server.db()
        row = c.execute("SELECT source FROM portal_insights WHERE date='2026-07-03'").fetchone()
        c.close()
        self.assertEqual(row["source"], "server")

    def test_sales_dashboard_parity(self):
        portal._ingest_hits.clear()
        self.login()
        for name in ("sales", "purchases", "fuel-commission", "fuel-dips", "insights", "invoices", "product-search",
                     "retail-pricing", "till-price-changes", "shifts", "last-year", "cost-overrides"):
            code, _, raw, _ = self.ingest(name, load(name + ".json"))
            self.assertEqual(code, 200, name + " " + raw.decode()[:400])
        code, _, raw, _ = self.ingest("last-year", {"year": 2025, "month": 11, "fromDate": "2025-11-01", "toDate": "2025-11-30", "groups": [{"name": "A", "qty": 1, "salesEx": 2, "gp": 1}]})
        self.assertEqual(code, 400, raw)
        self.assertIn(b"GP", raw)
        code, _, raw, _ = self.ingest("cost-overrides", {"asOf": "2026-11-10", "items": [
            {"code": "1", "costExCents": 1, "effectiveFrom": "2026-11-01", "source": "till"}
        ]})
        self.assertEqual(code, 400, raw)
        code, _, raw, _ = self.ingest("shifts", {"mediaNames": ["4111111111111111"], "days": [{
            "date": "2026-11-01", "media": [[0, 1, 1, 0, 1]]
        }]})
        self.assertEqual(code, 400, raw)
        # Full table replace, not a patch.
        c = server.db()
        n = c.execute("SELECT COUNT(*) AS n FROM portal_cost_overrides").fetchone()["n"]
        c.close()
        self.assertEqual(n, 3)

        page = self.authed("GET", "/portal")[2].decode()
        self.assertIn("Cost coverage", page)
        self.assertIn("87.2%", page)
        self.assertIn(">158<", page)
        self.assertIn("Daily shop average", page)
        self.assertIn("$6,933.32", page)
        self.assertIn("$25,018.09", page)
        self.assertIn("Cost override", page)
        self.assertIn("November 2026 · month-end projection", page)
        self.assertIn("9:30pm", page)
        self.assertIn("Australia/Brisbane", page)
        section = page.split('id="last-year"', 1)[1].split("</section>", 1)[0]
        self.assertIn("115,281.95", section)
        self.assertIn("$193,763.72", section)
        self.assertIn("Pro-rated", section)
        self.assertIn("2025", section)
        self.assertNotIn("GP", section)
        self.assertNotIn("coverage", section.lower())
        self.assertNotIn("missing", section.lower())
        for label in ("Sales", "Purchases", "Stock", "Fuel", "Staff", "Notes"):
            self.assertIn(f">{label}<", page)
        self.assertIn(">P&amp;L<", page)
        for label in ("Overview", "Daily", "Online", "Kitchen", "Departments", "Till exceptions"):
            self.assertIn(label, page)
        self.assertIn('class="on" href="/portal" aria-current="page"', page)

        last = self.authed("GET", "/portal/products?period=lastmonth&product=804040")[2].decode()
        self.assertNotIn("Cost override", last.split('id="product-804040"', 1)[-1].split("</section>", 1)[0])
        prod = self.authed("GET", "/portal/products?product=804040")[2].decode()
        block = prod.split('id="product-804040"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Cost override", block)
        self.assertIn("$1,320.64", block)
        self.assertIn("BACON EGG MUFFIN", prod)
        fuel_product = self.authed("GET", "/portal/products?product=2")[2].decode()
        self.assertIn("November 2025", fuel_product)
        self.assertIn("no cost or GP", fuel_product)

        depts = self.authed("GET", "/portal/departments")[2].decode()
        self.assertIn("BACON EGG MUFFIN", depts)
        self.assertIn("Avg fuel", depts)
        self.assertIn("Under 15%", depts)
        self.assertIn("Negative GP", depts)
        neg = self.authed("GET", "/portal/departments?low=negative")[2].decode()
        self.assertIn("24132", neg)

        kitchen = self.authed("GET", "/portal/kitchen?day=2026-11-10")[2].decode()
        self.assertIn("SAUSAGE ROLL", kitchen)
        self.assertIn("Month to date", kitchen)
        self.assertIn("$10,979.33", kitchen)

        purchases = self.authed("GET", "/portal/purchases")[2].decode()
        self.assertIn("TILL8122", purchases)
        self.assertIn("Previous period", purchases)
        self.assertIn("Weekly purchases", purchases)
        self.assertIn("By supplier", purchases)
        self.assertIn("By category", purchases)
        self.assertIn('href="/portal/purchases?view=category"', purchases)
        self.assertIn(">Invoices<", purchases)
        stock = self.authed("GET", "/portal/stock")[2].decode()
        self.assertIn(">On hand<", stock)
        self.assertIn(">Products<", stock)
        self.assertIn(">Pricing<", stock)
        self.assertIn(">Till prices<", stock)

        fuel = self.authed("GET", "/portal/fuel")[2].decode()
        self.assertIn("does not read or set pump prices", fuel)
        self.assertIn("Margin cpl", fuel)
        self.assertIn("Missing delivered-cost days: none", fuel)
        self.assertIn("Est. commission", fuel)

        dips = self.authed("GET", "/portal/dips")[2].decode()
        self.assertIn("Pump readings", dips)
        self.assertIn("does not read or set pump prices", dips)
        self.assertIn("Inferred inflow", dips)

        shifts = self.authed("GET", "/portal/shifts")[2].decode()
        self.assertIn("not a cash shortage", shifts.lower())
        self.assertIn("Drive Off", shifts)
        self.assertIn("IOU", shifts)
        self.assertIn("Cash drops", shifts)
        self.assertIn("Staff hours", shifts)
        window = self.authed("GET", "/portal/shifts?view=window")[2].decode()
        self.assertIn("19:10", window)

        commission = self.authed("GET", "/portal/commission")[2].decode()
        self.assertIn("$11,915.09", commission)
        self.assertIn("$9,000.00", commission)
        self.assertIn("ULP cpl", commission)

        till = self.authed("GET", "/portal/till-prices")[2].decode()
        self.assertIn("PREMIUM 95", till)
        self.assertIn("COST-ONLY", till)
        self.assertIn("2.0460", till)
        self.assertIn("$2.10", till)
        self.assertIn("Cost only", till)
        self.assertIn("does not write SwiftPOS", till)
        self.assertIn("CHICKEN BREAST WRAP", till)
        self.assertIn("Mainland Shredded Cheese", till)
        grocery = self.authed("GET", "/portal/till-prices?dept=Grocery")[2].decode()
        self.assertIn("ZERO COST BISCUIT", grocery)
        self.assertNotIn("CHICKEN BREAST WRAP", grocery.split('id="no-cost"', 1)[1])

        price = self.authed("GET", "/portal/pricing?product=10000")[2].decode()
        self.assertIn("Cost override", price)
        self.assertIn("$4.00", price)
        self.assertIn("does not write SwiftPOS", price)
        what = self.authed("GET", "/portal/pricing?what_cost=3.55&what_margin=35&what_gst=inc")[2].decode()
        self.assertIn("$6.50", what)
        self.assertIn("$6.95", what)
        self.assertIn("$6.99", what)

        notes = self.authed("GET", "/portal/notes")[2].decode()
        self.assertIn("9:30pm", notes)
        self.assertIn("sales ex GST", notes)

        # Invoices and staff hours still answer.
        invoices = self.authed("GET", "/portal/invoices")[2].decode()
        self.assertIn("Bega Dairy", invoices)
        self.assertIn('target="_blank"', invoices)
        hours = self.authed("GET", "/portal/hours?week=2026-11-09")[2].decode()
        self.assertIn("does not send hours to Xero", hours)

    def test_stock_on_hand(self):
        portal._ingest_hits.clear()
        status, _, body, _ = self.request("GET", "/api/portal/stock")
        self.assertEqual(status, 401)
        self.assertNotIn(b"baselineRule", body)
        self.login()
        code, _, raw, _ = self.ingest("product-search", load("product-search.json"))
        self.assertEqual(code, 200, raw)
        code, _, raw, _ = self.ingest("stock-movements", load("stock-movements.json"))
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["movements"], 2)

        def save(code, qty, day):
            page = self.authed("GET", "/portal/stock?pick=" + code)[2].decode()
            csrf = self.csrf_from(page)
            return self.authed("POST", "/portal/stock", urlencode({
                "csrf": csrf, "action": "set_count", "code": code, "qty": str(qty),
                "baseline_date": day, "baseline_time": "18:30", "note": "stocktake",
            }))

        status, hdrs, _, _ = save("804040", 40, "2026-11-08")
        self.assertEqual(status, 302, hdrs)
        self.assertEqual(hdrs.get("Location"), "/portal/stock?ok=1")
        page = self.authed("GET", "/portal/stock")[2].decode()
        row = page.split('id="stock-804040"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("BACON EGG MUFFIN", row)
        self.assertIn("ROADHOUSE BREAKFAST", row)
        self.assertIn(">40<", row)
        self.assertIn(">23<", row)
        self.assertIn(">12<", row)
        self.assertIn(">29<", row)
        self.assertIn("end of 8 Nov 2026", row)

        replaced = {"asOf": "2026-11-10", "movements": [
            {"code": "804040", "date": "2026-11-10", "source": "till-sales", "sold": 20, "received": 0},
        ]}
        self.assertEqual(self.ingest("stock-movements", replaced)[0], 200)
        self.assertEqual(self.ingest("stock-movements", {"asOf": "2026-11-08", "movements": [
            {"code": "804040", "date": "2026-11-08", "source": "till-sales", "sold": 100, "received": 0},
        ]})[0], 200)
        page = self.authed("GET", "/portal/stock")[2].decode()
        row = page.split('id="stock-804040"', 1)[1].split("</tr>", 1)[0]
        self.assertIn(">20<", row)
        self.assertIn(">32<", row)
        self.assertIn("1.6", row)
        self.assertNotIn(">100<", row)
        c = server.db()
        stored = c.execute(
            "SELECT COUNT(*) AS n, SUM(sold) AS sold FROM portal_stock_movements WHERE code='804040' AND move_date='2026-11-10' AND source='till-sales'"
        ).fetchone()
        c.close()
        self.assertEqual(stored["n"], 1)
        self.assertEqual(stored["sold"], 20)

        self.assertEqual(save("804040", 10, "2026-11-10")[0], 302)
        self.assertEqual(save("10000", 1, "2026-11-01")[0], 302)
        self.assertEqual(self.ingest("stock-movements", {"asOf": "2026-11-02", "movements": [
            {"code": "10000", "date": "2026-11-02", "source": "till-sales", "sold": 4, "received": 0},
        ]})[0], 200)
        page = self.authed("GET", "/portal/stock")[2].decode()
        muffin = page.split('id="stock-804040"', 1)[1].split("</tr>", 1)[0]
        self.assertIn(">10<", muffin)
        self.assertIn("to 40", page)
        self.assertIn("to 10", page)
        biscuit = page.split('id="stock-10000"', 1)[1].split("</tr>", 1)[0]
        self.assertIn('class="negative"', biscuit)
        self.assertIn(">-3<", biscuit)
        negative = self.authed("GET", "/portal/stock?filter=negative")[2].decode()
        self.assertIn("stock-10000", negative)
        self.assertNotIn("stock-804040", negative)

        status, _, body, _ = self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["timezone"], "Australia/Brisbane")
        self.assertIn("end of baselineDate", payload["baselineRule"])
        item = next(row for row in payload["products"] if row["code"] == "804040")
        self.assertEqual(item["baselineDate"], "2026-11-10")
        self.assertEqual(item["openingQty"], 10)
        self.assertEqual(item["onHand"], 10)
        self.assertEqual(item["group"], "ROADHOUSE BREAKFAST")
        self.assertEqual(self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer wrong"})[0], 401)
        bad = self.ingest("stock-movements", {"asOf": "2026-11-10", "movements": [
            {"code": "804040", "date": "2026-11-10", "source": "till-sales", "sold": 1, "received": 0, "reference": "4111111111111111"},
        ]})
        self.assertEqual(bad[0], 400)
        self.assertIn(b"card", bad[2].lower())
        c = server.db()
        sold = c.execute(
            "SELECT sold FROM portal_stock_movements WHERE code='804040' AND move_date='2026-11-10' AND source='till-sales'"
        ).fetchone()["sold"]
        c.close()
        self.assertEqual(sold, 20)

    def test_manual_stock_kitchen_range_and_chat(self):
        portal._ingest_hits.clear()
        self.login()
        self.assertEqual(self.ingest("product-search", load("product-search.json"))[0], 200)
        self.assertEqual(self.ingest("retail-pricing", load("retail-pricing.json"))[0], 200)
        self.assertEqual(self.ingest("sales", load("sales.json"))[0], 200)

        def post_stock(fields):
            page = self.authed("GET", "/portal/stock")[2].decode()
            fields = dict(fields)
            fields["csrf"] = self.csrf_from(page)
            return self.authed("POST", "/portal/stock", urlencode(fields))

        status, hdrs, _, _ = post_stock({
            "action": "add_manual", "name": "House sauce", "code": "", "barcode": "", "group": "Kitchen",
            "qty": "5", "baseline_date": "2026-11-01", "baseline_time": "23:59",
        })
        self.assertEqual(status, 302, hdrs)
        status, _, body, _ = self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})
        payload = json.loads(body)
        manual = next(row for row in payload["products"] if row.get("manual"))
        self.assertEqual(manual["code"], "M-0001")
        self.assertEqual(manual["name"], "House sauce")
        self.assertEqual(manual["openingQty"], 5)
        self.assertEqual(self.ingest("stock-movements", {"asOf": "2026-11-02", "movements": [
            {"code": "M-0001", "date": "2026-11-02", "source": "supplier-invoice", "sold": 0, "received": 2, "reference": "HAND"},
        ]})[0], 200)
        edited = post_stock({
            "action": "edit_manual", "old_code": "M-0001", "code": "SAUCE1", "name": "House sauce",
            "barcode": "123", "group": "Kitchen",
        })
        self.assertEqual(edited[0], 302, edited[2][:200])
        payload = json.loads(self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})[2])
        sauce = next(row for row in payload["products"] if row["code"] == "SAUCE1")
        self.assertTrue(sauce["manual"])
        self.assertEqual(sauce["onHand"], 7)
        self.assertEqual(sauce["barcode"], "123")
        self.assertEqual(post_stock({"action": "untrack", "code": "SAUCE1"})[0], 302)
        payload = json.loads(self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})[2])
        self.assertFalse(any(row["code"] == "SAUCE1" for row in payload["products"]))
        history = self.authed("GET", "/portal/stock")[2].decode()
        self.assertIn("House sauce", history)
        self.assertIn("untrack", history)

        depts = self.authed("GET", "/portal/products?dept=Roadhouse")[2].decode()
        self.assertIn("BACON EGG MUFFIN", depts)
        self.assertIn("ROADHOUSE BREAKFAST", depts)
        self.assertIn("All departments", depts)
        prices = self.authed("GET", "/portal/pricing?dept=Grocery")[2].decode()
        self.assertIn("ARNOTTS SHAPES", prices)
        self.assertIn("Suggested", prices)
        self.assertIn("All departments", prices)

        one_day = self.authed("GET", "/portal/kitchen?period=custom&from=2026-11-10&to=2026-11-10&item=14494")[2].decode()
        item = one_day.split('id="kitchen-item"', 1)[1].split("</section>", 1)[0]
        self.assertIn("SAUSAGE ROLL", item)
        self.assertIn(">12<", item)
        self.assertIn("$68.73", item)
        self.assertIn("No hourly breakdown", item)
        period = one_day.split('id="kitchen-period"', 1)[1].split("</section>", 1)[0]
        self.assertIn('<div class="lbl">Kitchen sales</div><b>$2,165.77</b>', period)
        self.assertIn("Month to date", period)
        groups = self.authed("GET", "/portal/kitchen?period=custom&from=2026-11-10&to=2026-11-10&dept=Hot%20Pies%20%26%20Sausage%20Rolls")[2].decode()
        self.assertIn("SAUSAGE ROLL", groups)
        self.assertIn("All kitchen groups", groups)

        token = self.csrf_from(self.authed("GET", "/portal")[2].decode())
        raw = json.dumps({"message": "What sold yesterday?", "page": "/portal/kitchen", "context": {"period": "yesterday"}}).encode()
        status, _, body, _ = self.request("POST", "/api/portal/chat", raw, {
            "Content-Type": "application/json", "X-CSRF-Token": token, "Content-Length": str(len(raw)),
        }, self.jar)
        self.assertEqual(status, 200, body)
        saved = json.loads(body)
        self.assertEqual(saved["status"], "offline")
        self.assertNotIn("PORTAL_CHAT", body.decode())
        thread = json.loads(self.authed("GET", "/api/portal/chat")[2])
        self.assertEqual(thread["messages"][0]["message"], "What sold yesterday?")
        self.assertIsNone(thread["messages"][0]["reply"])
        reply = json.dumps({"id": saved["id"], "reply": "Yesterday was **quiet**."}).encode()
        status, _, body, _ = self.request("POST", "/api/portal/chat/reply", reply, {
            "Content-Type": "application/json", "Authorization": "Bearer test-ingest-key", "Content-Length": str(len(reply)),
        })
        self.assertEqual(status, 200, body)
        thread = json.loads(self.authed("GET", "/api/portal/chat")[2])
        self.assertEqual(thread["messages"][0]["reply"], "Yesterday was **quiet**.")
        page = self.authed("GET", "/portal/kitchen")[2].decode()
        self.assertIn('id="help-panel"', page)
        self.assertIn("Today", page)
        self.assertIn("Yesterday", page)

        received = {}

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                received["auth"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(size))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args):
                return

        hook = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=hook.serve_forever, daemon=True).start()
        os.environ["PORTAL_CHAT_WEBHOOK_URL"] = "http://127.0.0.1:%s/hook" % hook.server_address[1]
        os.environ["PORTAL_CHAT_WEBHOOK_KEY"] = "chat-test-key"
        try:
            raw = json.dumps({"message": "Relay this", "page": "/portal", "context": {"period": "month"}}).encode()
            status, _, body, _ = self.request("POST", "/api/portal/chat", raw, {
                "Content-Type": "application/json", "X-CSRF-Token": token, "Content-Length": str(len(raw)),
            }, self.jar)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["status"], "sent")
            self.assertNotIn(b"chat-test-key", body)
            self.assertEqual(received["auth"], "Bearer chat-test-key")
            self.assertEqual(received["body"]["message"], "Relay this")
            self.assertEqual(received["body"]["page"], "/portal")
            self.assertEqual(received["body"]["context"]["period"], "month")
            self.assertEqual(received["body"]["context"]["onlineOrders"], "not loaded")
            self.assertIn("tillSales", received["body"]["context"])
            self.assertTrue(received["body"]["context"]["totalSales"].startswith("$"))
            self.assertTrue(received["body"]["context"]["shopGp"].startswith("till GP"))
            self.assertIn("createdAt", received["body"])
        finally:
            os.environ.pop("PORTAL_CHAT_WEBHOOK_URL", None)
            os.environ.pop("PORTAL_CHAT_WEBHOOK_KEY", None)
            hook.shutdown()
            hook.server_close()
        cleared = json.dumps({}).encode()
        status, _, body, _ = self.request("POST", "/api/portal/chat/clear", cleared, {
            "Content-Type": "application/json", "X-CSRF-Token": token, "Content-Length": str(len(cleared)),
        }, self.jar)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(self.authed("GET", "/api/portal/chat")[2])["messages"], [])

    def _clear_online_fixture(self):
        c = server.db()
        c.execute("DELETE FROM portal_online_days")
        c.execute("DELETE FROM portal_online_orders")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='online-orders'")
        c.execute("DELETE FROM portal_meta WHERE k='online-orders'")
        c.execute("DELETE FROM portal_sales_days WHERE date='2026-11-12'")
        c.execute("DELETE FROM portal_insights WHERE date='2026-11-12'")
        c.commit()
        c.close()

    def test_online_orders_add_to_sales(self):
        portal._ingest_hits.clear()
        self.login()
        self.addCleanup(self._clear_online_fixture)
        status, _, body, _ = self.authed("GET", "/portal/online")
        self.assertEqual(status, 200)
        missing = body.decode()
        self.assertIn("No online orders yet", missing)
        self.assertNotIn("Traceback", missing)
        overview = self.authed("GET", "/portal")[2].decode()
        self.assertIn("Online orders (Bopple)", overview)
        self.assertIn("not loaded yet", overview)
        self.assertIn("Till sales", overview)
        self.assertIn("Shop GP", overview)

        empty = self.ingest("online-orders", {"daily": [], "orders": []})
        self.assertEqual(empty[0], 400)
        data = load("online-orders.json")
        code, _, raw, _ = self.ingest("online-orders", data)
        self.assertEqual(code, 200, raw[:400])
        stored = json.loads(raw)
        self.assertEqual(stored["asOf"], "2026-11-11")
        self.assertEqual(stored["days"], len({row["date"] for row in data["daily"]}))
        self.assertEqual(stored["orders"], len({row["order_no"] for row in data["orders"]}))
        poisoned = json.loads(json.dumps(data))
        poisoned["orders"][0]["card"] = "4242424242424242"
        rejected = self.ingest("online-orders", poisoned)
        self.assertEqual(rejected[0], 400)
        self.assertNotIn(b"4242424242424242", rejected[2])
        c = server.db()
        self.assertIsNone(c.execute("SELECT 1 FROM portal_online_orders WHERE card_brand LIKE '%4242%'").fetchone())
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_online_orders WHERE order_no=?", (data["orders"][0]["order_no"],)).fetchone())
        c.close()

        page = self.authed("GET", "/portal/online")[2].decode()
        self.assertIn("Month to date", page)
        self.assertIn("Bopple fees", page)
        self.assertIn("Net payout", page)
        self.assertIn("26672951", page)
        self.assertIn("Visa", page)
        daily = page.split('id="online-daily"', 1)[1].split("</section>", 1)[0]
        self.assertLess(daily.index("11 Nov 2026"), daily.index("9 Nov 2026"))
        c = server.db()
        anchor = portal.online_anchor(c)
        mtd_rows = portal.online_days_between(c, anchor.replace(day=1), anchor)
        mtd = portal.online_totals(mtd_rows)
        c.close()
        mtd_html = page.split('id="online-mtd"', 1)[1].split('id="online-period"', 1)[0]
        self.assertIn(f"<b>{mtd['orders']}</b>", mtd_html)
        self.assertIn(portal.money(mtd["total"]), mtd_html)
        self.assertIn(portal.money(mtd["fees"]), mtd_html)
        self.assertIn(portal.money(mtd["net"]), mtd_html)

        filtered = self.authed("GET", "/portal/online?period=custom&from=2026-10-01&to=2026-11-11&day=2026-10-24")[2].decode()
        listing = filtered.split('id="online-order-list"', 1)[1]
        self.assertIn("26325169", listing)
        self.assertIn("-$77.40", listing)
        self.assertNotIn("26672951", listing)

        c = server.db()
        anchor = portal.anchor_day(c)
        _active, start, end = portal.period_bounds("month", None, None, anchor)
        till = sum(r["total"] or 0 for r in portal.sales_between(c, start, end))
        online = portal.online_totals(portal.online_days_between(c, start, end))
        gp_rows, _deltas = portal.parity().adjust_sales_days(c, portal.sales_between(c, start, end))
        gp = sum(r["gp"] or 0 for r in gp_rows)
        c.close()
        home = self.authed("GET", "/portal")[2].decode()
        split = home.split('id="sales-split"', 1)[1].split("</section>", 1)[0]
        total_card = split.split('id="total-sales"', 1)[1].split('id="till-sales"', 1)[0]
        till_card = split.split('id="till-sales"', 1)[1].split('id="online-sales"', 1)[0]
        online_card = split.split('id="online-sales"', 1)[1].split('id="shop-gp"', 1)[0]
        gp_card = split.split('id="shop-gp"', 1)[1]
        self.assertIn(portal.money(till + online["total"]), total_card)
        self.assertIn(portal.money(till), till_card)
        self.assertIn(portal.money(online["total"]), online_card)
        self.assertNotIn(portal.money(till + online["total"]), gp_card)
        self.assertIn("Till GP", gp_card)
        self.assertIn(portal.money(gp), gp_card)
        if online["total"]:
            self.assertNotEqual(portal.money(till + online["total"]), portal.money(till))

        os.environ["PORTAL_INSIGHTS_GENERATE"] = "1"
        try:
            portal._ingest_hits.clear()
            code, _, raw, _ = self.ingest("sales", {"asOf": "2026-11-12", "latestSalesDate": "2026-11-12", "periods": [{"daily": [
                {"date": "2026-11-12", "total": 50, "shop": 20, "fuel": 30, "gp": 7, "gpPct": 0.35, "coverage": 1, "coveredEx": 18, "missing": 0, "products": 1},
            ]}]})
            self.assertEqual(code, 200, raw)
            code, _, raw, _ = self.ingest("online-orders", {"daily": [
                {"date": "2026-11-12", "orders": 1, "total": 10, "fees": -0.4, "refunds": 0, "net": 9.6},
            ], "orders": [{
                "order_no": "9001", "time": "2026-11-12 01:00:00 PM (Thu)", "trading_date": "2026-11-12",
                "wallet": "Card", "card": "Visa", "total": 10, "fees": -0.4, "refunds": 0, "net": 9.6,
            }]})
            self.assertEqual(code, 200, raw)
            c = server.db()
            self.assertAlmostEqual(c.execute("SELECT total FROM portal_online_days WHERE date='2026-10-01'").fetchone()["total"], 126.17, places=2)
            row = c.execute("SELECT bullets, source FROM portal_insights WHERE date='2026-11-12'").fetchone()
            sales = portal.rows(c.execute("SELECT * FROM portal_sales_days"))
            amounts = portal.online_amounts(c)
            proj = portal.project_month(sales, [], None, "2026-11-12", amounts)
            c.close()
            self.assertEqual(row["source"], "server")
            text = " ".join(json.loads(row["bullets"]))
            self.assertIn(portal.money(proj["mtd"]["total"] + proj["mtd"]["online"]), text)
            self.assertIn("Bopple", text)
            self.assertIn("till GP", text)
            self.assertIn(portal.money(proj["mtd"]["gp"]), text)
        finally:
            os.environ["PORTAL_INSIGHTS_GENERATE"] = ""

        day = self.authed("GET", "/portal?period=custom&from=2026-11-12&to=2026-11-12")[2].decode()
        self.assertIn("1 completed sales day", day)
        split = day.split('id="sales-split"', 1)[1].split("</section>", 1)[0]
        self.assertIn("$60.00", split.split('id="total-sales"', 1)[1].split('id="till-sales"', 1)[0])
        self.assertIn("$50.00", split.split('id="till-sales"', 1)[1].split('id="online-sales"', 1)[0])
        self.assertIn("$10.00", split.split('id="online-sales"', 1)[1].split('id="shop-gp"', 1)[0])
        gp_card = split.split('id="shop-gp"', 1)[1]
        self.assertIn("$7.00", gp_card)
        self.assertNotIn("$60.00", gp_card)

        token = self.csrf_from(self.authed("GET", "/portal/online")[2].decode())
        raw = json.dumps({"message": "How were online orders?", "page": "/portal/online", "context": {"period": "month"}}).encode()
        status, _, body, _ = self.request("POST", "/api/portal/chat", raw, {
            "Content-Type": "application/json", "X-CSRF-Token": token, "Content-Length": str(len(raw)),
        }, self.jar)
        self.assertEqual(status, 200, body)
        thread = json.loads(self.authed("GET", "/api/portal/chat")[2])
        ctx = thread["messages"][-1]["context"]
        self.assertEqual(ctx["period"], "month")
        self.assertIn("gross", ctx["onlineOrders"])
        self.assertNotEqual(ctx["onlineOrders"], "not loaded")
        self.assertTrue(ctx["totalSales"].startswith("$"))
        self.assertTrue(ctx["shopGp"].startswith("till GP"))

    def test_invoice_paid_and_unpaid_lists(self):
        portal._ingest_hits.clear()
        self.login()
        c = server.db()
        c.execute("DELETE FROM portal_invoices")
        c.commit()
        c.close()
        code, _, raw, _ = self.ingest("invoices", load("invoices.json"))
        self.assertEqual(code, 200, raw[:300])
        page = self.authed("GET", "/portal/invoices")[2].decode()
        self.assertIn("Unpaid invoices", page)
        self.assertIn("Total owing", page)
        self.assertIn("Total paid", page)
        self.assertIn("Bega Dairy", page)
        self.assertIn('class="overdue"', page)
        self.assertIn('href="https://example.com/pay/bega/577803222"', page)
        self.assertIn('target="_blank"', page)
        self.assertIn('rel="noopener noreferrer"', page)
        self.assertNotIn("Telstra", page)
        unpaid_rows, paid_rows = portal.invoice_lists(server.db(), portal.today())
        owing = sum(row["amount_due"] or 0 for row in unpaid_rows)
        self.assertIn(portal.money(owing), page.split('id="unpaid-total"', 1)[1].split('id="overdue-total"', 1)[0])
        self.assertIn("<b>—</b>", page.split('id="paid-total"', 1)[1].split('id="invoice-tabs"', 1)[0])

        paid = self.authed("GET", "/portal/invoices?list=paid")[2].decode()
        paid_table = paid.split('id="paid-list"', 1)[1]
        self.assertIn("Telstra", paid_table)
        self.assertIn("Paid invoices", paid_table)
        self.assertNotIn("Bega Dairy", paid_table)
        self.assertNotIn("Pay", paid_table)
        self.assertNotIn('class="overdue"', paid_table)
        self.assertNotIn("https://example.com/pay/", paid)

        code, _, raw, _ = self.ingest("invoices", {"date": "2026-11-11", "invoices": [
            {
                "supplier": "Paid Co", "invoice_number": "P-1", "date": "2026-10-02", "due_date": "2026-10-16",
                "amount_due": 0, "amount": 40, "paid_date": "2026-11-01", "status": "paid",
                "pay_url": "https://example.com/pay/paid-co/P-1",
            },
            {
                "supplier": "Void Co", "invoice_number": "V-1", "date": "2026-10-03", "due_date": "2026-10-17",
                "amount_due": 12, "status": "void",
            },
        ]})
        self.assertEqual(code, 200, raw[:300])
        unpaid = self.authed("GET", "/portal/invoices")[2].decode()
        self.assertIn("Bega Dairy", unpaid)
        self.assertNotIn("Paid Co", unpaid.split('id="invoice-list"', 1)[1])
        self.assertNotIn("Void Co", unpaid)
        self.assertNotIn("https://example.com/pay/paid-co/P-1", unpaid)
        paid = self.authed("GET", "/portal/invoices?list=paid")[2].decode()
        paid_table = paid.split('id="paid-list"', 1)[1]
        self.assertIn("Paid Co", paid_table)
        self.assertIn("Telstra", paid_table)
        self.assertIn("1 Nov 2026", paid_table)
        self.assertIn("$40.00", paid.split('id="paid-total"', 1)[1].split('id="invoice-tabs"', 1)[0])
        self.assertIn("no total in the file", paid)
        self.assertNotIn("https://example.com/pay/paid-co/P-1", paid)
        self.assertNotIn("Void Co", paid)
        self.assertNotIn(">Pay<", paid_table)

    def _clear_exceptions(self):
        c = server.db()
        c.execute("DELETE FROM portal_shift_exceptions")
        c.execute("DELETE FROM portal_snapshots WHERE dataset='shift-exceptions'")
        c.execute("DELETE FROM portal_meta WHERE k='shift-exceptions'")
        c.commit()
        c.close()

    def test_shift_exceptions(self):
        import portal_exceptions
        portal._ingest_hits.clear()
        self._clear_exceptions()
        self.addCleanup(self._clear_exceptions)
        self.login()
        status, _, body, _ = self.authed("GET", "/portal/exceptions")
        self.assertEqual(status, 200)
        empty = body.decode()
        self.assertIn("No till exceptions yet", empty)
        self.assertIn('class="on" href="/portal/exceptions" aria-current="page"', empty)
        self.assertIn('name="csrf"', empty)
        self.assertNotIn("Traceback", empty)
        home = self.authed("GET", "/portal")[2].decode()
        card = home.split('id="overview-exceptions"', 1)[1].split("</section>", 1)[0]
        self.assertIn("not loaded yet", card)
        self.assertIn('href="/portal/exceptions"', card)
        self.assertIn("Till exceptions", home)

        data = load("shift-exceptions.json")
        code, _, raw, _ = self.ingest("shift-exceptions", data)
        self.assertEqual(code, 200, raw[:500])
        stored = json.loads(raw)
        self.assertEqual(stored["asOf"], "2026-11-10")
        self.assertEqual(stored["dates"], 1)
        self.assertEqual(stored["rows"], 6)
        self.assertEqual(stored["replaced"], ["2026-11-10"])
        nov9 = {
            "date": "2026-11-09",
            "timezone": "Australia/Brisbane",
            "rows": [{
                "type": "account", "account_type": "IOU", "date": "2026-11-09", "time": "16:40:02",
                "receipt": "362934", "staff": "Silkwood Clerk 1", "item": "RED BULL ENERGY DRINK 473ML x2",
                "quantity": 2, "amount": 11.98, "outstanding": 11.98, "paid_on_account": 0,
                "customer": None, "status": "unpaid", "status_basis": "allocated_payments",
                "lines": [{"item": "RED BULL ENERGY DRINK 473ML", "plu": "45110", "quantity": 2, "amount": 11.98, "adjustment": False}],
            }],
        }
        code, _, raw, _ = self.ingest("shift-exceptions", nov9)
        self.assertEqual(code, 200, raw[:400])
        again = json.loads(raw)
        self.assertEqual(again["asOf"], "2026-11-10")
        self.assertEqual(again["rows"], 1)
        self.assertEqual(again["replaced"], ["2026-11-09"])

        self.assertEqual(portal_exceptions._mask_secrets("4242424242424242"), "••••")
        self.assertNotIn("4242", portal_exceptions._mask_secrets("paid on 4242 4242 4242 4242"))

        page = self.authed("GET", "/portal/exceptions")[2].decode()
        self.assertIn("Paid status for named accounts is an estimate.", page)
        self.assertIn("ORANGE &amp; MANGO", page)
        self.assertNotIn("ORANGE & MANGO", page.split('id="exception-rows"', 1)[1].split("</section>", 1)[0])
        self.assertIn("Short dated", page)
        self.assertIn("Silkwood Clerk 1", page)
        self.assertIn("362100", page)
        self.assertIn("adjustment", page)
        self.assertIn("Estimate", page)
        table = page.split('id="exception-rows"', 1)[1].split("</section>", 1)[0]
        order = ["361911", "362200", "362150", "362110", "362101", "362100", "362934"]
        positions = [table.index(number) for number in order]
        self.assertEqual(positions, sorted(positions))
        staff = page.split('id="exception-staff"', 1)[1].split("</section>", 1)[0]
        self.assertLess(staff.index("Silkwood Clerk 1"), staff.index("Alex"))
        self.assertIn(">2<", staff)
        self.assertIn(">1<", staff)

        c = server.db()
        overrides = portal.rows(c.execute("SELECT difference, amount FROM portal_shift_exceptions WHERE exc_type='price_override'"))
        owed = portal.rows(c.execute(
            "SELECT exc_type, outstanding FROM portal_shift_exceptions WHERE exc_type IN ('drive_off','account')"
        ))
        c.close()
        difference = sum(row["difference"] or 0 for row in overrides)
        outstanding = sum(row["outstanding"] or 0 for row in owed)
        account_owed = sum(row["outstanding"] or 0 for row in owed if row["exc_type"] == "account")
        drive_owed = sum(row["outstanding"] or 0 for row in owed if row["exc_type"] == "drive_off")
        self.assertAlmostEqual(difference, sum(row["difference"] for row in data["rows"] if row["type"] == "price_override"), places=2)
        totals = page.split('id="exception-totals"', 1)[1].split('id="exception-staff"', 1)[0]
        override_card = totals.split('id="exception-price_override"', 1)[1].split('id="exception-drive_off"', 1)[0]
        drive_card = totals.split('id="exception-drive_off"', 1)[1].split('id="exception-account"', 1)[0]
        account_card = totals.split('id="exception-account"', 1)[1]
        self.assertIn("<b>3</b>", override_card)
        self.assertIn("Price difference", override_card)
        self.assertIn(portal.money(difference), override_card)
        self.assertIn(portal.money(drive_owed), drive_card)
        self.assertIn("1 unpaid", drive_card)
        self.assertIn("<b>3</b>", account_card)
        self.assertIn(portal.money(account_owed), account_card)
        self.assertIn("1 unpaid", account_card)
        self.assertIn("1 partial", account_card)

        drives = self.authed("GET", "/portal/exceptions?type=drive_off")[2].decode()
        drive_table = drives.split('id="exception-rows"', 1)[1].split("</section>", 1)[0]
        self.assertIn("361911", drive_table)
        self.assertNotIn("362100", drive_table)
        self.assertNotIn("SILKWOOD STATE SCHOOL", drive_table)
        self.assertIn("Paid status for named accounts is an estimate.", drives)
        self.assertIn("type=drive_off", drives)
        accounts = self.authed("GET", "/portal/exceptions?type=account")[2].decode()
        account_table = accounts.split('id="exception-rows"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(account_table.count('class="pill warn">Estimate'), 1)
        self.assertIn("SILKWOOD STATE SCHOOL", account_table)
        self.assertNotIn("DIESEL", account_table)
        one_day = self.authed("GET", "/portal/exceptions?period=custom&from=2026-11-09&to=2026-11-09")[2].decode()
        self.assertIn("362934", one_day)
        self.assertNotIn("362100", one_day)
        last_month = self.authed("GET", "/portal/exceptions?period=lastmonth")[2].decode()
        self.assertIn("No till exceptions in this range.", last_month)
        self.assertNotIn("362100", last_month)

        home = self.authed("GET", "/portal")[2].decode()
        card = home.split('id="overview-exceptions"', 1)[1].split("</section>", 1)[0]
        self.assertIn("<b>7</b>", card)
        self.assertIn("3 price overrides", card)
        self.assertIn("1 drive-off", card)
        self.assertIn("3 account charges", card)
        self.assertIn(portal.money(outstanding), card)
        self.assertIn("Paid status for named accounts is an estimate.", card)
        notes = self.authed("GET", "/portal/notes")[2].decode()
        self.assertIn("Paid status for named on-account customers is an estimate.", notes)
        self.assertIn("Till exceptions: 2026-11-10", notes)

        replaced = json.loads(json.dumps(data))
        replaced["rows"] = [row for row in replaced["rows"] if row["staff"] != "Alex"]
        for row in replaced["rows"]:
            if row["receipt"] == "361911":
                row["status"] = "paid"
                row["outstanding"] = 0
                row["paid_on_account"] = row["amount"]
        code, _, raw, _ = self.ingest("shift-exceptions", replaced)
        self.assertEqual(code, 200, raw[:400])
        self.assertEqual(json.loads(raw)["rows"], 5)
        c = server.db()
        drive = c.execute("SELECT status, outstanding FROM portal_shift_exceptions WHERE receipt='361911'").fetchone()
        self.assertEqual(drive["status"], "paid")
        self.assertEqual(drive["outstanding"], 0)
        self.assertIsNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE staff='Alex'").fetchone())
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='362934'").fetchone())
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='362100'").fetchone())
        c.close()

        code, _, raw, _ = self.ingest("shift-exceptions", {"date": "2026-11-09", "rows": []})
        self.assertEqual(code, 200, raw[:300])
        self.assertEqual(json.loads(raw)["rows"], 0)
        c = server.db()
        self.assertIsNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='362934'").fetchone())
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='362100'").fetchone())
        c.close()

        batch = {"days": [
            {"date": "2026-11-08", "rows": [{
                "type": "drive_off", "account_type": "Drive Off", "time": "12:00:00", "receipt": 361000,
                "staff": "Silkwood Clerk 1", "item": "UNLEADED", "quantity": 10, "amount": 20,
                "outstanding": 20, "paid_on_account": 0, "status": "unpaid", "status_basis": "allocated_payments",
            }]},
            {"date": "2026-11-07", "rows": []},
        ]}
        code, _, raw, _ = self.ingest("shift-exceptions", batch)
        self.assertEqual(code, 200, raw[:400])
        self.assertEqual(json.loads(raw)["replaced"], ["2026-11-08", "2026-11-07"])
        c = server.db()
        self.assertEqual(c.execute("SELECT receipt FROM portal_shift_exceptions WHERE trade_date='2026-11-08'").fetchone()["receipt"], "361000")
        kept = c.execute("SELECT COUNT(*) AS n FROM portal_shift_exceptions WHERE trade_date='2026-11-10'").fetchone()["n"]
        c.close()
        self.assertEqual(kept, 5)

        flat = {"dates": ["2026-10-02", "2026-10-03"], "rows": [{
            "type": "price_override", "subtype": "shop", "date": "2026-10-02", "time": "08:00:00",
            "receipt": "340001", "staff": "Silkwood Clerk 1", "item": "Chicken chips", "quantity": 1,
            "normal_price": 5.99, "charged_price": 4, "difference": -1.99, "amount": 4,
        }]}
        code, _, raw, _ = self.ingest("shift-exceptions", flat)
        self.assertEqual(code, 200, raw[:400])
        self.assertEqual(sorted(json.loads(raw)["replaced"]), ["2026-10-02", "2026-10-03"])
        c = server.db()
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='340001'").fetchone())
        self.assertIsNone(c.execute("SELECT 1 FROM portal_shift_exceptions WHERE trade_date='2026-10-03'").fetchone())
        meta = json.loads(c.execute("SELECT v FROM portal_meta WHERE k='shift-exceptions'").fetchone()["v"])
        self.assertEqual(meta["asOf"], "2026-11-10")
        c.close()

        dup = {"date": "2026-10-04", "rows": [
            {"type": "price_override", "subtype": "shop", "time": "09:00:00", "receipt": "340010",
             "staff": "Silkwood Clerk 1", "item": "Chicken chips", "quantity": 1,
             "normal_price": 5, "charged_price": 4, "difference": -1, "amount": 4},
            {"type": "price_override", "subtype": "shop", "time": "09:00:00", "receipt": "340010",
             "staff": "Silkwood Clerk 1", "item": "Chicken chips", "quantity": 1,
             "normal_price": 5, "charged_price": 3, "difference": -2, "amount": 3},
        ]}
        code, _, raw, _ = self.ingest("shift-exceptions", dup)
        self.assertEqual(code, 200, raw[:300])
        self.assertEqual(json.loads(raw)["rows"], 1)
        c = server.db()
        self.assertEqual(c.execute("SELECT amount FROM portal_shift_exceptions WHERE receipt='340010'").fetchone()["amount"], 3)
        c.close()

        def reject(payload):
            portal._ingest_hits.clear()
            status, _, body, _ = self.ingest("shift-exceptions", payload)
            self.assertEqual(status, 400, body[:300])
            self.assertNotIn(b"4242424242424242", body)
            self.assertNotIn(b"123456789012", body)
            c = server.db()
            still = c.execute("SELECT 1 FROM portal_shift_exceptions WHERE receipt='362100'").fetchone()
            c.close()
            self.assertIsNotNone(still)

        poisoned = json.loads(json.dumps(data))
        poisoned["rows"][0]["customer"] = "4242424242424242"
        reject(poisoned)
        poisoned["rows"][0]["customer"] = None
        poisoned["rows"][0]["card_number"] = "4111"
        reject(poisoned)
        poisoned["rows"][0].pop("card_number")
        poisoned["rows"][0]["bank_account"] = "12345678"
        reject(poisoned)
        poisoned["rows"][0].pop("bank_account")
        poisoned["rows"][0]["item"] = "123456789012"
        reject(poisoned)
        poisoned = json.loads(json.dumps(data))
        poisoned["rows"][0]["date"] = "2026-11-09"
        reject(poisoned)
        reject({"date": "2026-11-10", "rows": [{"type": "void", "time": "09:15:00", "receipt": "1", "staff": "A", "item": "B", "amount": 1}]})
        reject({"rows": []})
        self.assertNotIn("4242424242424242", self.authed("GET", "/portal/exceptions")[2].decode())


    def test_online_order_items_search_and_top(self):
        import importlib.util
        portal._ingest_hits.clear()
        self.login()
        self.addCleanup(self._clear_online_fixture)
        spec = importlib.util.spec_from_file_location(
            "parse_scheduled_orders", ROOT / "tools" / "parse_scheduled_orders.py",
        )
        parser = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(parser)
        parsed = parser.parse_scheduled_orders(ROOT / "tools" / "fixtures" / "scheduled-orders.csv")
        orders = []
        for number, info in parsed.items():
            gross = 0.0
            for item in info["items"]:
                gross += float(item["total"] or 0)
                for mod in item["modifiers"]:
                    gross += float(mod["total"] or 0)
            orders.append({
                "order_no": number,
                "time": info["fulfilment_date"] + " 12:00:00 PM (Wed)",
                "trading_date": info["fulfilment_date"],
                "wallet": "Card",
                "card": "Visa",
                "total": round(gross, 2),
                "fees": 0,
                "refunds": 0,
                "net": round(gross, 2),
                "customer_name": info["customer_name"],
                "order_type": info["order_type"],
                "fulfilment_time": info["fulfilment_time"],
                "items": info["items"],
            })
        code, _, raw, _ = self.ingest("online-orders", {"asOf": "2026-11-11", "orders": orders})
        self.assertEqual(code, 200, raw[:400])
        page = self.authed("GET", "/portal/online")[2].decode()
        self.assertIn("Jess Tabone", page)
        self.assertIn("Medium Chips", page)
        self.assertIn("Chicken Salt", page)
        self.assertIn("Pickup", page)
        self.assertIn("02:21pm", page)
        self.assertIn("Top online items", page)
        self.assertIn('id="online-search"', page)
        self.assertIn("Visa", page)
        top = page.split('id="online-top-items"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Small Chips", top)
        self.assertNotIn("Chicken Salt", top)

        found = self.authed("GET", "/portal/online?q=Jess+Tabone")[2].decode()
        listing = found.split('id="online-order-list"', 1)[1]
        self.assertIn("Jess Tabone", listing)
        self.assertNotIn("Ben Coutts", listing)
        self.assertIn("Medium Chips", listing)
        nuggets = self.authed("GET", "/portal/online?q=nugget")[2].decode()
        self.assertIn("15 Crunchy Chicken Nuggets", nuggets)
        self.assertNotIn("Helen Belbin", nuggets.split('id="online-order-list"', 1)[1])

        plain = json.loads(json.dumps(orders[0]))
        for key in ("customer_name", "order_type", "fulfilment_time", "items"):
            plain.pop(key)
        code, _, raw, _ = self.ingest("online-orders", {"orders": [plain]})
        self.assertEqual(code, 200, raw[:300])
        c = server.db()
        kept = c.execute(
            "SELECT customer_name, items FROM portal_online_orders WHERE order_no=?",
            (plain["order_no"],),
        ).fetchone()
        c.close()
        self.assertEqual(kept["customer_name"], orders[0]["customer_name"])
        self.assertIn("Medium Chips", kept["items"])

        poisoned = json.loads(json.dumps(orders[0]))
        poisoned["customer_name"] = "4242424242424242"
        rejected = self.ingest("online-orders", {"orders": [poisoned]})
        self.assertEqual(rejected[0], 400)
        self.assertNotIn(b"4242424242424242", rejected[2])

    def test_stock_barcode_links(self):
        import portal_stock
        portal._ingest_hits.clear()
        self.assertIn("012345000065", portal_stock.barcode_keys("01234565"))
        self.assertIn("0012345000065", portal_stock.barcode_keys("01234565"))
        self.assertNotIn("012345000065", portal_stock.barcode_keys("01234566"))

        self.assertEqual(self.request("GET", "/api/portal/stock/barcode?barcode=9310072028866")[0], 401)
        self.assertEqual(self.request("POST", "/api/portal/stock/barcode", b"{}", {
            "Content-Type": "application/json", "Content-Length": "2",
        })[0], 401)
        self.assertEqual(self.request(
            "GET", "/api/portal/stock/barcode?barcode=9310072028866",
            headers={"Authorization": "Bearer test-ingest-key"},
        )[0], 401)

        self.login()

        def post_json(payload, token="omit", cookies=None):
            raw = json.dumps(payload).encode()
            headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
            if token != "omit":
                headers["X-CSRF-Token"] = token
            return self.request(
                "POST", "/api/portal/stock/barcode", raw, headers,
                self.jar if cookies is None else cookies,
            )

        def movement_rows():
            c = server.db()
            rows = [tuple(row) for row in c.execute(
                "SELECT movement_key, code, move_date, source, sold, received FROM portal_stock_movements ORDER BY movement_key"
            )]
            c.close()
            return rows

        try:
            self.assertEqual(self.ingest("product-search", load("product-search.json"))[0], 200)
            self.assertEqual(self.ingest("retail-pricing", load("retail-pricing.json"))[0], 200)
            self.assertEqual(self.ingest("stock-movements", load("stock-movements.json"))[0], 200)
            before_moves = movement_rows()
            self.assertTrue(before_moves)

            page = self.authed("GET", "/portal/stock")[2].decode()
            token = self.csrf_from(page)
            self.assertIn('id="stock-scan"', page)
            self.assertIn("Scan barcode", page)
            self.assertIn("camera=(self)", self.authed("GET", "/portal/stock")[1].get("Permissions-Policy", ""))
            self.assertIn("camera=(),", self.authed("GET", "/portal")[1].get("Permissions-Policy", ""))
            self.assertIn("payment=()", self.request("GET", "/healthz")[1].get("Permissions-Policy", ""))
            self.assertIn('id="stock-scan-mode"', page)
            self.assertIn("Keep camera open", page)
            self.assertIn("/static/stock-scan.js", page)
            self.assertIn('name="q"', page)
            self.assertNotIn("stock-scan.js", self.authed("GET", "/portal")[2].decode())

            script = self.request("GET", "/static/stock-scan.js")
            self.assertEqual(script[0], 200)
            self.assertIn(b"BarcodeDetector", script[2])
            self.assertIn(b"Camera permission was denied", script[2])
            self.assertIn(b"/static/zxing.js", script[2])
            self.assertIn(b"getTracks", script[2])
            self.assertIn(b".stop()", script[2])
            self.assertNotIn(b"https://", script[2])
            self.assertNotIn(b"http://", script[2])
            zxing = self.request("GET", "/static/zxing.js")
            self.assertEqual(zxing[0], 200)
            self.assertIn("javascript", zxing[1].get("Content-Type", ""))
            self.assertIn(b"BrowserMultiFormatReader", zxing[2])
            self.assertIn(b"Apache License", zxing[2])

            shapes = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=9310072028866")[2])
            self.assertTrue(shapes["ok"])
            self.assertEqual(shapes["code"], "10000")
            self.assertEqual(shapes["source"], "catalog")
            self.assertIn("ARNOTTS", shapes["name"])
            short = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=2901")[2])
            self.assertEqual(short["code"], "1010")
            self.assertEqual(short["source"], "catalog")
            fuel = self.authed("GET", "/api/portal/stock/barcode?barcode=2")
            self.assertEqual(fuel[0], 400)
            self.assertNotIn(b"UNLEADED", fuel[2])
            missing = self.authed("GET", "/api/portal/stock/barcode?barcode=9900000000099")
            self.assertEqual(missing[0], 404)
            self.assertIn(b"Barcode not linked", missing[2])
            self.assertIn("ARNOTTS", self.authed("GET", "/portal/stock?q=9310072028866")[2].decode())

            self.assertEqual(post_json({"barcode": "9900000000011", "code": "804040"})[0], 403)
            self.assertEqual(post_json({"barcode": "9900000000011", "code": "804040"}, token="nope")[0], 403)
            no_cookie = {k: v for k, v in self.jar.items() if k != "silkwood_csrf"}
            self.assertEqual(post_json({"barcode": "9900000000011", "code": "804040"}, token=token, cookies=no_cookie)[0], 403)
            unknown = post_json({"barcode": "9900000000011", "code": "NO-SUCH"}, token=token)
            self.assertEqual(unknown[0], 400, unknown[2])
            pan = "4111111111111111"
            card = post_json({"barcode": pan, "code": "804040"}, token=token)
            self.assertEqual(card[0], 400, card[2])
            self.assertNotIn(pan.encode(), card[2])
            self.assertIn(b"card", card[2].lower())

            for barcode in ("9900000000011", "9900000000028"):
                linked = post_json({"barcode": barcode, "code": "804040"}, token=token)
                self.assertEqual(linked[0], 200, linked[2])
                body = json.loads(linked[2])
                self.assertTrue(body["ok"])
                self.assertEqual(body["code"], "804040")
                self.assertIsNone(body["movedFrom"])
                found = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=" + barcode)[2])
                self.assertEqual(found["code"], "804040")
                self.assertEqual(found["source"], "link")
                self.assertIn("BACON", found["name"])
            again = json.loads(post_json({"barcode": "9900000000011", "code": "804040"}, token=token)[2])
            self.assertIsNone(again["movedFrom"])
            moved = json.loads(post_json({"barcode": "9900000000011", "code": "10000"}, token=token)[2])
            self.assertEqual(moved["movedFrom"], "804040")
            self.assertEqual(json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=9900000000011")[2])["code"], "10000")
            self.assertEqual(json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=9900000000028")[2])["code"], "804040")

            upc = post_json({"barcode": "012345000065", "code": "10000"}, token=token)
            self.assertEqual(upc[0], 200, upc[2])
            for barcode in ("01234565", "0012345000065", "012345000065"):
                hit = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=" + barcode)[2])
                self.assertEqual(hit["code"], "10000", barcode)
                self.assertEqual(hit["source"], "link", barcode)

            unlinked = self.authed("GET", "/portal/stock?link=9900000000004&q=muffin")[2].decode()
            self.assertIn("Barcode not linked", unlinked)
            self.assertIn("BACON EGG MUFFIN", unlinked)
            self.assertIn('id="stock-search"', unlinked)
            choose = self.authed("GET", "/portal/stock?link=9900000000004&pick=804040&q=muffin")[2].decode()
            self.assertIn('id="barcode-link"', choose)
            self.assertIn("Link barcode", choose)
            status, hdrs, _, _ = self.authed("POST", "/portal/stock", urlencode({
                "csrf": self.csrf_from(choose), "action": "link_barcode",
                "barcode": "9900000000004", "code": "804040",
            }))
            self.assertEqual(status, 302, hdrs)
            self.assertEqual(hdrs.get("Location"), "/portal/stock?pick=804040&ok=linked")
            saved = self.authed("GET", hdrs.get("Location"))[2].decode()
            self.assertIn("Barcode linked", saved)
            self.assertIn('value="804040"', saved)
            self.assertEqual(movement_rows(), before_moves)

            c = server.db()
            stored = c.execute(
                "SELECT code, created_by FROM portal_product_barcodes WHERE barcode=?",
                ("9900000000028",),
            ).fetchone()
            c.close()
            self.assertEqual(stored["code"], "804040")
            self.assertEqual(stored["created_by"], "astron")

            page = self.authed("GET", "/portal/stock")[2].decode()
            added = self.authed("POST", "/portal/stock", urlencode({
                "csrf": self.csrf_from(page), "action": "add_manual", "name": "Scan biscuit",
                "code": "SCAN1", "barcode": "87654321", "group": "Kitchen",
                "qty": "4", "baseline_date": "2026-11-01", "baseline_time": "23:59",
            }))
            self.assertEqual(added[0], 302, added[2][:240])
            manual = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=87654321")[2])
            self.assertEqual(manual["code"], "SCAN1")
            self.assertEqual(manual["source"], "manual")
            self.assertTrue(manual["tracked"])
            self.assertEqual(manual["onHand"], 4)
            extra = post_json({"barcode": "87654322", "code": "SCAN1"}, token=token)
            self.assertEqual(extra[0], 200, extra[2])
            page = self.authed("GET", "/portal/stock?edit=SCAN1")[2].decode()
            renamed = self.authed("POST", "/portal/stock", urlencode({
                "csrf": self.csrf_from(page), "action": "edit_manual", "old_code": "SCAN1",
                "code": "SCAN2", "name": "Scan biscuit", "barcode": "87654321", "group": "Kitchen",
            }))
            self.assertEqual(renamed[0], 302, renamed[2][:240])
            self.assertEqual(json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=87654322")[2])["code"], "SCAN2")
            self.assertEqual(json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=87654321")[2])["code"], "SCAN2")
            payload = json.loads(self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})[2])
            biscuit = next(row for row in payload["products"] if row["code"] == "SCAN2")
            self.assertEqual(biscuit["onHand"], 4)
            self.assertEqual(biscuit["barcode"], "87654321")
            self.assertEqual(movement_rows(), before_moves)

            twin = load("product-search.json")
            twin["products"] = list(twin["products"]) + [[
                "55501", "TWIN BAR TEST", 46, "9310000000011,9310000000028", 100, 50, 1, "",
            ]]
            self.assertEqual(self.ingest("product-search", twin)[0], 200)
            for barcode in ("9310000000011", "9310000000028"):
                hit = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=" + barcode)[2])
                self.assertEqual(hit["code"], "55501", barcode)
                self.assertEqual(hit["source"], "catalog", barcode)
            self.assertEqual(self.ingest("product-search", load("product-search.json"))[0], 200)
            self.assertEqual(self.authed("GET", "/api/portal/stock/barcode?barcode=9310000000011")[0], 404)

            priced = load("retail-pricing.json")
            priced["rows"] = [list(row) for row in priced["rows"]]
            priced["rows"][1][3] = "4006381333931"
            self.assertEqual(self.ingest("retail-pricing", priced)[0], 200)
            priced_hit = json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=4006381333931")[2])
            self.assertEqual(priced_hit["code"], "804040")
            self.assertEqual(priced_hit["source"], "pricing")
            self.assertEqual(json.loads(self.authed("GET", "/api/portal/stock/barcode?barcode=9310072028866")[2])["source"], "catalog")
        finally:
            c = server.db()
            c.execute("DELETE FROM portal_product_barcodes")
            c.execute("DELETE FROM portal_stock_counts WHERE code IN ('SCAN1', 'SCAN2', '55501')")
            c.execute("DELETE FROM portal_stock_items WHERE code IN ('SCAN1', 'SCAN2', '55501')")
            c.execute("DELETE FROM portal_stock_movements WHERE code IN ('SCAN1', 'SCAN2', '55501')")
            c.commit()
            c.close()
            portal._ingest_hits.clear()
            self.ingest("product-search", load("product-search.json"))
            self.ingest("retail-pricing", load("retail-pricing.json"))

    def test_barcode_map_ingest_and_scan(self):
        import portal_stock
        portal._ingest_hits.clear()
        self.assertEqual(
            portal_stock._barcode_tokens("9305555555558 9305555555565"),
            ["9305555555558", "9305555555565"],
        )
        self.assertEqual(portal_stock._barcode_tokens("111, 222\t333|444"), ["111", "222", "333", "444"])

        denied = self.ingest("barcode-map", {
            "products": [["77001", "SHELF ONLY SOAP", "9305555555551"]],
        }, key="nope")
        self.assertEqual(denied[0], 401)

        self.login()
        archive = load("product-search.json")
        self.assertFalse(any(str(row[0]) == "77001" for row in archive["products"]))
        self.assertEqual(self.ingest("product-search", archive)[0], 200)
        self.assertEqual(self.authed("GET", "/api/portal/stock/barcode?barcode=9305555555551")[0], 404)

        shaped = self.ingest("barcode-map", {"rows": []})
        self.assertEqual(shaped[0], 400)
        self.assertIn(b"products", shaped[2])

        products = [
            ["77001", "FIRST", "9305555555551"],
            ["77001", "SHELF ONLY SOAP", "9305555555551"],
            ["77003", "SPACE JOINED BISCUIT", "9305555555558 9305555555565"],
            ["77004", "LIST JOINED CHIPS", ["9305555555572", "9305555555589"]],
            ["77005", "UPC MAP CHOCOLATE", "012345000065"],
            ["77099", "SHOULD NOT WIN", "9310072028866"],
            ["77006", "LINK LOSER", "9900000000082"],
            ["77008", "COMMA JOINED MINT", "9305555555626,9305555555633"],
            [88001, "NUMBER PLU", "9305555555640"],
        ]
        code, _, raw, _ = self.ingest("barcode-map", {"products": products})
        self.assertEqual(code, 200, raw[:300])
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dataset"], "barcode-map")
        self.assertEqual(body["asOf"], "2026-11-11")
        self.assertEqual(body["products"], 8)
        self.assertEqual(body["barcodes"], 11)
        notes = self.authed("GET", "/portal/notes")[2].decode()
        self.assertIn("Barcode map: 2026-11-11", notes)

        def lookup(barcode):
            status, _, payload, _ = self.authed("GET", "/api/portal/stock/barcode?barcode=" + barcode)
            return status, json.loads(payload)

        status, hit = lookup("9305555555551")
        self.assertEqual(status, 200, hit)
        self.assertTrue(hit["ok"])
        self.assertEqual(hit["code"], "77001")
        self.assertEqual(hit["name"], "SHELF ONLY SOAP")
        self.assertEqual(hit["source"], "barcode-map")
        self.assertFalse(hit["tracked"])
        self.assertIsNone(hit["onHand"])

        for barcode in ("9305555555558", "9305555555565"):
            status, hit = lookup(barcode)
            self.assertEqual(status, 200, hit)
            self.assertEqual(hit["code"], "77003", barcode)
            self.assertEqual(hit["source"], "barcode-map", barcode)
        for barcode in ("9305555555572", "9305555555589"):
            status, hit = lookup(barcode)
            self.assertEqual(hit["code"], "77004", barcode)
            self.assertEqual(hit["source"], "barcode-map", barcode)
        for barcode in ("9305555555626", "9305555555633"):
            status, hit = lookup(barcode)
            self.assertEqual(hit["code"], "77008", barcode)
        status, numbered = lookup("9305555555640")
        self.assertEqual(status, 200, numbered)
        self.assertEqual(numbered["code"], "88001")
        self.assertEqual(numbered["name"], "NUMBER PLU")

        c = server.db()
        c.execute(
            "DELETE FROM portal_product_barcodes WHERE barcode IN ('012345000065','0012345000065','01234565')"
        )
        c.commit()
        c.close()
        for barcode in ("01234565", "0012345000065", "012345000065"):
            status, hit = lookup(barcode)
            self.assertEqual(status, 200, hit)
            self.assertEqual(hit["code"], "77005", barcode)
            self.assertEqual(hit["source"], "barcode-map", barcode)
            self.assertEqual(hit["name"], "UPC MAP CHOCOLATE", barcode)

        status, catalog_hit = lookup("9310072028866")
        self.assertEqual(status, 200, catalog_hit)
        self.assertEqual(catalog_hit["code"], "10000")
        self.assertEqual(catalog_hit["source"], "catalog")
        self.assertIn("ARNOTTS", catalog_hit["name"])

        page = self.authed("GET", "/portal/stock")[2].decode()
        token = self.csrf_from(page)
        raw_link = json.dumps({"barcode": "9900000000082", "code": "804040"}).encode()
        linked = self.request("POST", "/api/portal/stock/barcode", raw_link, {
            "Content-Type": "application/json",
            "Content-Length": str(len(raw_link)),
            "X-CSRF-Token": token,
        }, self.jar)
        self.assertEqual(linked[0], 200, linked[2])
        status, link_hit = lookup("9900000000082")
        self.assertEqual(status, 200, link_hit)
        self.assertEqual(link_hit["code"], "804040")
        self.assertEqual(link_hit["source"], "link")
        self.assertIn("BACON", link_hit["name"])
        self.assertEqual(lookup("9305555555551")[1]["source"], "barcode-map")

        pick = self.authed("GET", "/portal/stock?pick=77001")[2].decode()
        self.assertIn('id="stock-pick">SHELF ONLY SOAP', pick)
        self.assertIn('name="code" value="77001"', pick)
        missing = self.authed("POST", "/portal/stock", urlencode({
            "csrf": self.csrf_from(pick), "action": "set_count", "code": "NO-SUCH",
            "qty": "1", "baseline_date": "2026-11-10", "baseline_time": "18:30",
        }))
        self.assertEqual(missing[0], 400)
        self.assertIn("Choose a product from the catalog.", missing[2].decode())
        saved = self.authed("POST", "/portal/stock", urlencode({
            "csrf": self.csrf_from(pick), "action": "set_count", "code": "77001",
            "qty": "6", "baseline_date": "2026-11-10", "baseline_time": "18:30", "note": "scanned",
        }))
        self.assertEqual(saved[0], 302, saved[1])
        self.assertEqual(saved[1].get("Location"), "/portal/stock?ok=1")
        page = self.authed("GET", "/portal/stock")[2].decode()
        row = page.split('id="stock-77001"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("SHELF ONLY SOAP", row)
        self.assertIn(">6<", row)
        self.assertIn("SHELF ONLY SOAP", page.split('id="stock-history"', 1)[1])
        status, counted = lookup("9305555555551")
        self.assertEqual(counted["tracked"], True)
        self.assertEqual(counted["onHand"], 6)
        payload = json.loads(self.request(
            "GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"},
        )[2])
        item = next(row for row in payload["products"] if row["code"] == "77001")
        self.assertEqual(item["name"], "SHELF ONLY SOAP")
        self.assertEqual(item["onHand"], 6)
        self.assertEqual(item["openingQty"], 6)
        self.assertEqual(item["soldSince"], 0)
        self.assertEqual(item["receivedSince"], 0)
        self.assertFalse(item["manual"])
        c = server.db()
        moves = c.execute("SELECT COUNT(*) AS n FROM portal_stock_movements WHERE code='77001'").fetchone()["n"]
        c.close()
        self.assertEqual(moves, 0)

        rejected = self.ingest("barcode-map", {"products": [["77001", 5, "9305555555551"]]})
        self.assertEqual(rejected[0], 400)
        pan = "4111111111111111"
        rejected = self.ingest("barcode-map", {"products": [["77001", pan + " soap", "9305555555551"]]})
        self.assertEqual(rejected[0], 400)
        self.assertNotIn(pan.encode(), rejected[2])
        rejected = self.ingest("barcode-map", {"products": [["77001", "SHELF ONLY SOAP", pan]]})
        self.assertEqual(rejected[0], 400)
        self.assertNotIn(pan.encode(), rejected[2])
        self.assertEqual(lookup("9305555555551")[1]["code"], "77001")

        plain = json.dumps({"dataset": "barcode-map", "data": {"products": products}}).encode()
        bad_gzip = self.request("POST", "/api/portal/ingest", b"not-gzip", {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "Authorization": "Bearer test-ingest-key",
            "Content-Length": "8",
        })
        self.assertEqual(bad_gzip[0], 400)
        self.assertIn(b"gzip", bad_gzip[2])
        deflate = self.request("POST", "/api/portal/ingest", plain, {
            "Content-Type": "application/json",
            "Content-Encoding": "deflate",
            "Authorization": "Bearer test-ingest-key",
            "Content-Length": str(len(plain)),
        })
        self.assertEqual(deflate[0], 400)
        self.assertIn(b"gzip", deflate[2])
        self.assertEqual(lookup("9305555555551")[1]["name"], "SHELF ONLY SOAP")

        bulk = []
        for i in range(4400):
            bulk.append([f"9{i:05d}", f"BULK ITEM {i}", f"98{i:011d}"])
        packed = json.dumps({
            "dataset": "barcode-map",
            "data": {"asOf": "2026-11-12", "products": bulk},
        }).encode()
        self.assertGreater(len(packed), 100_000)
        self.assertLess(len(packed), portal.INGEST_MAX)
        wire = gzip.compress(packed)
        self.assertLess(len(wire), len(packed))
        status, _, raw, _ = self.request("POST", "/api/portal/ingest", wire, {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "Authorization": "Bearer test-ingest-key",
            "Content-Length": str(len(wire)),
        })
        self.assertEqual(status, 200, raw[:300])
        replaced = json.loads(raw)
        self.assertEqual(replaced["products"], 4400)
        self.assertEqual(replaced["barcodes"], 4400)
        self.assertEqual(replaced["asOf"], "2026-11-12")
        self.assertEqual(lookup("9305555555551")[0], 404)
        status, first = lookup("9800000000000")
        self.assertEqual(status, 200, first)
        self.assertEqual(first["code"], "900000")
        self.assertEqual(first["name"], "BULK ITEM 0")
        self.assertEqual(first["source"], "barcode-map")
        status, last = lookup(f"98{4399:011d}")
        self.assertEqual(status, 200, last)
        self.assertEqual(last["code"], "904399")
        self.assertEqual(lookup("9310072028866")[1]["source"], "catalog")
        payload = json.loads(self.request(
            "GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"},
        )[2])
        kept = next(row for row in payload["products"] if row["code"] == "77001")
        self.assertEqual(kept["onHand"], 6)
        self.assertEqual(kept["soldSince"], 0)

    def test_month_lines_projection_and_last_year(self):
        """Shop, food and fuel-litre month lines, plus last-year-monthly ingest."""
        nov = date(2026, 11, 1)
        through = date(2026, 11, 3)
        weekday = {
            "2026-11-01": 10, "2026-11-02": 20, "2026-11-03": 30,
            "2026-10-25": 99, "2026-10-26": 99, "2026-10-27": 99,
            "2026-10-28": 40, "2026-10-29": 50, "2026-10-30": 60, "2026-10-31": 70,
        }
        projected = portal.project_metric(weekday, nov, through)
        self.assertEqual(projected["method"], "weekday")
        self.assertEqual(projected["daysTraded"], 3)
        self.assertEqual(projected["daysInMonth"], 30)
        self.assertEqual(projected["mtd"], 60)
        self.assertEqual(projected["projected"], 1150)

        prefer_month = dict(weekday)
        del prefer_month["2026-11-01"]
        sunday_from_prior = portal.project_metric(prefer_month, nov, through)
        self.assertEqual(sunday_from_prior["method"], "weekday")
        self.assertEqual(sunday_from_prior["mtd"], 50)
        # No Sunday in November, so the 25 Oct Sunday (99) is used. 4 remaining Sundays.
        self.assertEqual(sunday_from_prior["projected"], 1496)

        outside_four_weeks = {
            "2026-11-02": 20, "2026-11-03": 30, "2026-10-04": 8,
            "2026-10-28": 40, "2026-10-29": 50, "2026-10-30": 60, "2026-10-31": 70,
        }
        averaged = portal.project_metric(outside_four_weeks, nov, through)
        self.assertEqual(averaged["method"], "average")
        self.assertEqual(averaged["projected"], 750)
        self.assertEqual(portal.project_metric({"2026-11-01": 0, "2026-11-02": 10}, nov, date(2026, 11, 2))["daysTraded"], 2)

        october = portal.project_metric({"2026-10-01": 5, "2026-10-02": 7}, date(2026, 10, 1), date(2026, 11, 10))
        self.assertEqual(october["method"], "actual")
        self.assertEqual(october["status"], "actual")
        self.assertEqual(october["mtd"], 12)
        self.assertEqual(october["projected"], 12)
        self.assertEqual(october["daysTraded"], 2)
        self.assertEqual(october["daysInMonth"], 31)

        december = portal.project_metric({}, date(2026, 12, 1), date(2026, 11, 10))
        self.assertEqual(december["status"], "empty")
        self.assertIsNone(december["mtd"])
        self.assertIsNone(december["projected"])

        portal._ingest_hits.clear()
        self.login()
        c = server.db()
        c.execute("DELETE FROM portal_ly_monthly")
        c.execute("DELETE FROM portal_meta WHERE k='last-year-monthly'")
        c.commit()
        c.close()
        self.addCleanup(self._clear_last_year_monthly)

        denied = self.ingest("last-year-monthly", {"month": "2025-11", "shop_sales_inc": 1}, key="nope")
        self.assertEqual(denied[0], 401)
        self.assertNotIn(b"nope", denied[2])
        bad = self.ingest("last-year-monthly", {"months": [{"month": "2025-13", "shop_sales_inc": 1}]})
        self.assertEqual(bad[0], 400)
        both = self.ingest("last-year-monthly", {"month": "2025-11", "months": [{"month": "2025-11"}]})
        self.assertEqual(both[0], 400)
        pan = "4111111111111111"
        leaked = self.ingest("last-year-monthly", {"month": "2025-11", "shop_sales_inc": 1, "note": pan})
        self.assertEqual(leaked[0], 400)
        self.assertNotIn(pan.encode(), leaked[2])

        code, _, raw, _ = self.ingest("last-year-monthly", {"months": [
            {"month": "2025-09", "shop_sales_inc": 1, "food_sales_inc": 1, "fuel_litres": 1, "source": "first", "note": "first"},
            {"month": "2025-09", "shop_sales_inc": 2, "food_sales_inc": None, "fuel_litres": 3, "source": "kept", "note": ""},
            {"month": "2025-10", "shop_sales_inc": 500, "food_sales_inc": 40, "fuel_litres": 80, "source": "October sheet", "note": "till only"},
        ]})
        self.assertEqual(code, 200, raw)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dataset"], "last-year-monthly")
        self.assertEqual(body["months"], 2)
        self.assertEqual(body["asOf"], "2025-10-31")
        c = server.db()
        sept = dict(c.execute("SELECT * FROM portal_ly_monthly WHERE month='2025-09'").fetchone())
        c.close()
        self.assertEqual(sept["shop_sales_inc"], 2)
        self.assertIsNone(sept["food_sales_inc"])
        self.assertEqual(sept["fuel_litres"], 3)
        self.assertEqual(sept["source"], "kept")

        code, _, raw, _ = self.ingest("last-year-monthly", {
            "month": "2025-10", "shop_sales_inc": None, "food_sales_inc": 40, "fuel_litres": 80, "source": "October sheet", "note": "shop missing",
        })
        self.assertEqual(code, 200, raw)
        c = server.db()
        oct_row = dict(c.execute("SELECT * FROM portal_ly_monthly WHERE month='2025-10'").fetchone())
        still = c.execute("SELECT shop_sales_inc FROM portal_ly_monthly WHERE month='2025-09'").fetchone()["shop_sales_inc"]
        c.close()
        self.assertIsNone(oct_row["shop_sales_inc"])
        self.assertEqual(oct_row["food_sales_inc"], 40)
        self.assertEqual(still, 2)

        self.assertEqual(self.ingest("sales", load("sales.json"))[0], 200)
        self.assertEqual(self.ingest("fuel-commission", load("fuel-commission.json"))[0], 200)
        c = server.db()
        through_iso = portal.data_through(c)
        anchor = date.fromisoformat(through_iso)
        shop_days = portal.shop_sales_by_date(c)
        food_days = portal.kitchen_sales_by_date(c)
        fuel_days = portal.fuel_litres_by_date(c)
        c.close()
        shop = portal.project_metric(shop_days, date(anchor.year, anchor.month, 1), anchor)
        food = portal.project_metric(food_days, date(anchor.year, anchor.month, 1), anchor)
        fuel = portal.project_metric(fuel_days, date(anchor.year, anchor.month, 1), anchor)
        self.assertEqual(shop["method"], "weekday")
        self.assertEqual(food["method"], "weekday")
        self.assertEqual(fuel["method"], "weekday")
        self.assertGreater(shop["daysTraded"], 0)
        self.assertNotEqual(shop["projected"], shop["mtd"])

        home = self.authed("GET", "/portal")[2].decode()
        self.assertIn("November 2026 · month-end projection", home)
        card = home.split('id="month-lines"', 1)[1].split("</section>", 1)[0]
        self.assertIn('data-phase="project"', card)
        self.assertIn("Shop sales", card)
        self.assertIn("Food sales", card)
        self.assertIn("Fuel litres", card)
        self.assertIn(portal.PROJECTION_NOTES["weekday"], card)
        self.assertNotIn(portal.PROJECTION_NOTES["average"], card)
        self.assertIn("Till only", card)
        self.assertIn("do not include Bopple", card)
        self.assertIn("already part of shop sales", card)
        self.assertIn("No last-year figure yet", card)
        shop_line = card.split('id="line-shop"', 1)[1].split('id="line-food"', 1)[0]
        food_line = card.split('id="line-food"', 1)[1].split('id="line-fuel"', 1)[0]
        fuel_line = card.split('id="line-fuel"', 1)[1]
        self.assertIn(portal.money(shop["mtd"]), shop_line.split('id="line-shop-mtd"', 1)[1].split('id="line-shop-days"', 1)[0])
        self.assertIn(f"{shop['daysTraded']} of {shop['daysInMonth']}", shop_line)
        self.assertIn(portal.money(shop["projected"]), shop_line.split('id="line-shop-projected"', 1)[1].split('id="line-shop-ly"', 1)[0])
        self.assertIn(portal.money(food["mtd"]), food_line.split('id="line-food-mtd"', 1)[1].split('id="line-food-days"', 1)[0])
        self.assertIn(portal.litres(fuel["mtd"]), fuel_line.split('id="line-fuel-mtd"', 1)[1].split('id="line-fuel-days"', 1)[0])
        self.assertIn(portal.litres(fuel["projected"]), fuel_line.split('id="line-fuel-projected"', 1)[1].split('id="line-fuel-ly"', 1)[0])
        self.assertNotIn("$0.00", shop_line.split('id="line-shop-ly"', 1)[1])
        self.assertNotIn("0.00 L", fuel_line.split('id="line-fuel-ly"', 1)[1])
        self.assertIn('data-method="weekday"', shop_line)

        one_day = self.authed("GET", "/portal?period=custom&from=2026-11-01&to=2026-11-01")[2].decode()
        self.assertIn("1 completed sales day", one_day)
        one_card = one_day.split('id="month-lines"', 1)[1].split("</section>", 1)[0]
        self.assertIn(f"{shop['daysTraded']} of {shop['daysInMonth']}", one_card)
        self.assertIn(portal.money(shop["projected"]), one_card)

        last = self.authed("GET", "/portal?period=lastmonth")[2].decode()
        last_card = last.split('id="month-lines"', 1)[1].split("</section>", 1)[0]
        self.assertIn("October 2026", last_card)
        self.assertIn('data-phase="actual"', last_card)
        self.assertNotIn("Projected month-end", last_card)
        self.assertIn(portal.PROJECTION_NOTES["actual"], last_card)
        self.assertIn("shop missing", last_card)
        oct_shop = portal.project_metric(shop_days, date(2026, 10, 1), anchor)
        oct_food = portal.project_metric(food_days, date(2026, 10, 1), anchor)
        self.assertEqual(oct_shop["method"], "actual")
        self.assertIn(f"{oct_shop['daysTraded']} of {oct_shop['daysInMonth']}", last_card)
        self.assertIn(portal.money(oct_shop["projected"]), last_card.split('id="line-shop-projected"', 1)[1].split('id="line-shop-ly"', 1)[0])
        oct_shop_ly = last_card.split('id="line-shop-ly"', 1)[1].split('id="line-food"', 1)[0]
        oct_food_ly = last_card.split('id="line-food-ly"', 1)[1].split("</article>", 1)[0]
        self.assertIn("No last-year figure yet", oct_shop_ly)
        self.assertNotIn("$0.00", oct_shop_ly)
        self.assertIn(portal.money(40), oct_food_ly)
        food_change = portal._ly_change(oct_food["projected"], 40)
        self.assertIsNotNone(food_change)
        self.assertIn(f"{abs(food_change):.1f}% vs Oct 2025", oct_food_ly)

        code, _, raw, _ = self.ingest("last-year-monthly", {
            "asOf": "2026-11-12",
            "months": [{
                "month": "2025-11",
                "shop_sales_inc": 123456.78,
                "food_sales_inc": None,
                "fuel_litres": 0,
                "source": "Owner upload",
                "note": "Food not extracted yet",
            }],
        })
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["asOf"], "2026-11-12")
        compared = self.authed("GET", "/portal")[2].decode()
        compared_card = compared.split('id="month-lines"', 1)[1].split("</section>", 1)[0]
        shop_ly = compared_card.split('id="line-shop-ly"', 1)[1].split("</article>", 1)[0]
        food_ly = compared_card.split('id="line-food-ly"', 1)[1].split("</article>", 1)[0]
        fuel_ly = compared_card.split('id="line-fuel-ly"', 1)[1].split("</article>", 1)[0]
        self.assertIn("$123,456.78", shop_ly)
        self.assertNotIn("No last-year figure yet", shop_ly)
        shop_change = portal._ly_change(shop["projected"], 123456.78)
        self.assertIn(f"{abs(shop_change):.1f}% vs Nov 2025", shop_ly)
        self.assertIn("No last-year figure yet", food_ly)
        self.assertNotIn("$0.00", food_ly)
        self.assertIn("0.00 L", fuel_ly)
        self.assertNotIn("No last-year figure yet", fuel_ly)
        self.assertNotIn("% vs Nov 2025", fuel_ly)
        self.assertIn("Food not extracted yet", compared_card)
        c = server.db()
        untouched = dict(c.execute("SELECT shop_sales_inc, food_sales_inc FROM portal_ly_monthly WHERE month='2025-10'").fetchone())
        c.close()
        self.assertIsNone(untouched["shop_sales_inc"])
        self.assertEqual(untouched["food_sales_inc"], 40)

        future = self.authed("GET", "/portal?period=custom&from=2026-12-01&to=2026-12-31")[2].decode()
        future_card = future.split('id="month-lines"', 1)[1].split("</section>", 1)[0]
        self.assertIn("December 2026", future_card)
        self.assertIn("No shop sales loaded", future_card)
        self.assertIn("No kitchen sales loaded", future_card)
        self.assertIn("No fuel litres loaded", future_card)
        self.assertNotIn("$0.00", future_card.split('id="line-shop"', 1)[1].split('id="line-food"', 1)[0])
        self.assertNotIn("0.00 L", future_card.split('id="line-fuel"', 1)[1])

    def _clear_last_year_monthly(self):
        c = server.db()
        try:
            c.execute("DELETE FROM portal_ly_monthly")
            c.execute("DELETE FROM portal_meta WHERE k='last-year-monthly'")
            c.execute("DELETE FROM portal_snapshots WHERE dataset='last-year-monthly'")
            c.commit()
        finally:
            c.close()

    def test_owner_invoice_payments_survive_reingest(self):
        portal._ingest_hits.clear()
        self.login()
        c = server.db()
        c.execute("DELETE FROM portal_invoices")
        c.execute("DELETE FROM portal_invoice_payments")
        c.commit()
        c.close()
        code, _, raw, _ = self.ingest("invoices", load("invoices.json"))
        self.assertEqual(code, 200, raw[:300])
        page = self.authed("GET", "/portal/invoices")[2].decode()
        self.assertIn("Mark as paid", page)
        self.assertIn('name="method"', page)
        self.assertIn("Direct debit", page)
        self.assertIn('href="https://example.com/pay/bega/577803222"', page)
        token = self.csrf_from(page)
        form = urlencode({
            "csrf": token, "action": "save_payment", "supplier": "Bega Dairy", "invoice_number": "577803222",
            "method": "Cash", "paid_on": "2026-11-11", "amount": "", "note": "till float",
        })
        status, hdrs, body, _ = self.authed("POST", "/portal/invoices", form)
        self.assertEqual(status, 302, body[:300])
        self.assertIn("list=paid", hdrs.get("Location", ""))
        c = server.db()
        saved = dict(c.execute("SELECT * FROM portal_invoice_payments").fetchone())
        c.close()
        self.assertAlmostEqual(saved["amount"], 89.72, places=2)
        self.assertEqual(saved["method"], "Cash")
        self.assertEqual(saved["paid_on"], "2026-11-11")
        self.assertEqual(saved["note"], "till float")
        unpaid = self.authed("GET", "/portal/invoices")[2].decode()
        unpaid_list = unpaid.split('id="invoice-list"', 1)[1]
        self.assertNotIn("Bega Dairy", unpaid_list)
        self.assertIn('href="https://example.com/pay/smokestix/14027"', unpaid_list)
        paid = self.authed("GET", "/portal/invoices?list=paid")[2].decode()
        paid_list = paid.split('id="paid-list"', 1)[1]
        self.assertIn("Paid – awaiting Xero match", paid_list)
        self.assertIn("Cash", paid_list)
        self.assertIn("11 Nov 2026", paid_list)
        self.assertNotIn(">Pay<", paid_list)
        self.assertNotIn("https://example.com/pay/bega", paid)

        token = self.csrf_from(paid)
        edited = urlencode({
            "csrf": token, "action": "save_payment", "supplier": "Bega Dairy", "invoice_number": "577803222",
            "method": "Bank transfer", "paid_on": "2026-11-10", "amount": "90", "note": "bank",
        })
        status, _, body, _ = self.authed("POST", "/portal/invoices?list=paid", edited)
        self.assertEqual(status, 302, body[:200])
        c = server.db()
        saved = dict(c.execute("SELECT method, amount, note FROM portal_invoice_payments").fetchone())
        c.close()
        self.assertEqual(saved["method"], "Bank transfer")
        self.assertAlmostEqual(saved["amount"], 90, places=2)

        code, _, raw, _ = self.ingest("invoices", {"date": "2026-11-12", "invoices": [{
            "supplier": "Bega Dairy", "invoice_number": "577803222", "invoice_id": "xero-bega-1",
            "date": "2026-09-08", "due_date": "2026-09-15", "amount_due": 10, "status": "unpaid",
        }]})
        self.assertEqual(code, 200, raw[:300])
        c = server.db()
        kept = dict(c.execute("SELECT amount, method, note, xero_invoice_id FROM portal_invoice_payments").fetchone())
        c.close()
        self.assertAlmostEqual(kept["amount"], 90, places=2)
        self.assertEqual(kept["method"], "Bank transfer")
        self.assertEqual(kept["note"], "bank")
        self.assertEqual(kept["xero_invoice_id"], "xero-bega-1")
        waiting = json.loads(self.request("GET", "/api/portal/invoice-payments", headers={"Authorization": "Bearer test-ingest-key"})[2])
        self.assertEqual(waiting["payments"][0]["invoiceId"], "xero-bega-1")
        self.assertEqual(waiting["payments"][0]["invoiceNumber"], "577803222")
        self.assertEqual(waiting["payments"][0]["supplier"], "Bega Dairy")
        self.assertEqual(waiting["payments"][0]["method"], "Bank transfer")
        self.assertEqual(waiting["payments"][0]["date"], "2026-11-10")
        self.assertEqual(waiting["payments"][0]["note"], "bank")
        self.assertAlmostEqual(waiting["payments"][0]["amount"], 90, places=2)

        code, _, raw, _ = self.ingest("invoices", {"date": "2026-11-12", "sync": True, "invoices": [{
            "supplier": "Bega Dairy", "invoice_number": "577803222", "date": "2026-09-08",
            "due_date": "2026-09-15", "amount_due": 0, "amount": 90, "paid_date": "2026-11-11", "status": "paid",
        }]})
        self.assertEqual(code, 200, raw[:300])
        c = server.db()
        still = c.execute("SELECT amount, note, matched_at FROM portal_invoice_payments").fetchone()
        c.close()
        self.assertAlmostEqual(still["amount"], 90, places=2)
        self.assertEqual(still["note"], "bank")
        self.assertIsNone(still["matched_at"])
        matched_page = self.authed("GET", "/portal/invoices?list=paid")[2].decode()
        self.assertIn("Paid – matched in Xero", matched_page.split('id="paid-list"', 1)[1])
        self.assertIn("Bank transfer", matched_page)
        self.assertEqual(json.loads(self.request("GET", "/api/portal/invoice-payments", headers={"Authorization": "Bearer test-ingest-key"})[2])["payments"], [])
        token = self.csrf_from(matched_page)
        undo = urlencode({
            "csrf": token, "action": "undo_payment", "supplier": "Bega Dairy", "invoice_number": "577803222",
        })
        status, _, body, _ = self.authed("POST", "/portal/invoices?list=paid", undo)
        self.assertEqual(status, 400, body[:300])
        self.assertIn(b"matched in Xero", body)
        c = server.db()
        self.assertIsNotNone(c.execute("SELECT 1 FROM portal_invoice_payments").fetchone())
        c.close()

        fresh = self.ingest("invoices", {"date": "2026-11-12", "invoices": [{
            "supplier": "Tully Pies", "invoice_number": "TILL8122", "date": "2026-11-10",
            "due_date": "2026-12-10", "amount_due": 118.50, "status": "unpaid",
        }]})
        self.assertEqual(fresh[0], 200, fresh[2][:300])
        token = self.csrf_from(self.authed("GET", "/portal/invoices")[2].decode())
        bad_note = urlencode({
            "csrf": token, "action": "save_payment", "supplier": "Tully Pies", "invoice_number": "TILL8122",
            "method": "Card", "paid_on": "2026-11-11", "amount": "", "note": "4242424242424242",
        })
        refused = self.authed("POST", "/portal/invoices", bad_note)
        self.assertEqual(refused[0], 400)
        self.assertIn(b"card", refused[2].lower())
        c = server.db()
        self.assertIsNone(c.execute("SELECT 1 FROM portal_invoice_payments WHERE supplier='Tully Pies'").fetchone())
        c.close()
        token = self.csrf_from(self.authed("GET", "/portal/invoices")[2].decode())
        mark = urlencode({
            "csrf": token, "action": "save_payment", "supplier": "Tully Pies", "invoice_number": "TILL8122",
            "method": "Direct debit", "paid_on": "2026-11-11", "amount": "118.50", "note": "",
        })
        self.assertEqual(self.authed("POST", "/portal/invoices", mark)[0], 302)
        listed = json.loads(self.request("GET", "/api/portal/invoice-payments", headers={"Authorization": "Bearer test-ingest-key"})[2])
        self.assertEqual(listed["payments"][0]["supplier"], "Tully Pies")
        payload = json.dumps({
            "supplier": "Tully Pies", "invoiceNumber": "TILL8122", "xeroPaymentReference": "BANK-1",
        }).encode()
        status, _, body, _ = self.request("POST", "/api/portal/invoice-payments/match", payload, {
            "Content-Type": "application/json", "Authorization": "Bearer test-ingest-key", "Content-Length": str(len(payload)),
        })
        self.assertEqual(status, 200, body[:300])
        matched = json.loads(body)
        self.assertTrue(matched["ok"])
        self.assertEqual(matched["xeroPaymentReference"], "BANK-1")
        self.assertFalse(matched["alreadyMatched"])
        self.assertEqual(matched["invoiceNumber"], "TILL8122")
        status, _, body, _ = self.request("POST", "/api/portal/invoice-payments/match", payload, {
            "Content-Type": "application/json", "Authorization": "Bearer test-ingest-key", "Content-Length": str(len(payload)),
        })
        self.assertEqual(status, 200, body[:300])
        self.assertTrue(json.loads(body)["alreadyMatched"])
        self.assertEqual(json.loads(body)["xeroPaymentReference"], "BANK-1")
        self.assertEqual(json.loads(self.request("GET", "/api/portal/invoice-payments", headers={"Authorization": "Bearer test-ingest-key"})[2])["payments"], [])
        token = self.csrf_from(self.authed("GET", "/portal/invoices?list=paid")[2].decode())
        again = urlencode({
            "csrf": token, "action": "save_payment", "supplier": "Tully Pies", "invoice_number": "TILL8122",
            "method": "Cash", "paid_on": "2026-11-11", "amount": "1", "note": "",
        })
        status, _, body, _ = self.authed("POST", "/portal/invoices?list=paid", again)
        self.assertEqual(status, 400)
        self.assertIn(b"matched in Xero", body)

        status, _, body, _ = self.request("GET", "/api/portal/invoice-payments", headers={"Authorization": "Bearer nope"})
        self.assertEqual(status, 401)
        self.assertNotIn(b"nope", body)
        status, _, body, _ = self.request("POST", "/api/portal/invoice-payments/match", payload, {
            "Content-Type": "application/json", "Authorization": "Bearer nope", "Content-Length": str(len(payload)),
        })
        self.assertEqual(status, 401)
        self.assertNotIn(b"nope", body)
        os.environ["PORTAL_INGEST_KEY"] = ""
        try:
            status, _, body, _ = self.request("GET", "/api/portal/invoice-payments")
            self.assertEqual(status, 503)
            self.assertNotIn(b"test-ingest-key", body)
        finally:
            os.environ["PORTAL_INGEST_KEY"] = "test-ingest-key"

    def test_purchase_filters_and_invoice_supplier(self):
        portal._ingest_hits.clear()
        self.login()
        self.ingest("purchases", load("purchases.json"))
        self.ingest("invoices", load("invoices.json"))
        page = self.authed("GET", "/portal/purchases")[2].decode()
        self.assertIn("This week", page)
        self.assertIn("This month", page)
        self.assertIn("Last month", page)
        self.assertIn("All suppliers", page)
        self.assertIn('id="purchase-filters"', page)
        self.assertIn(">Clear<", page)
        self.assertIn("TILL8122", page.split('id="purchase-bills"', 1)[1])
        week = self.authed("GET", "/portal/purchases?period=week")[2].decode()
        week_bills = week.split('id="purchase-bills"', 1)[1].split('id="purchase-weeks"', 1)[0]
        self.assertIn("TILL8122", week_bills)
        self.assertNotIn("TILL8019", week_bills)
        last = self.authed("GET", "/portal/purchases?period=lastmonth")[2].decode()
        last_bills = last.split('id="purchase-bills"', 1)[1].split('id="purchase-weeks"', 1)[0]
        self.assertIn("TILL8062", last_bills)
        self.assertNotIn("TILL8122", last_bills)
        custom = self.authed("GET", "/portal/purchases?period=custom&from=2026-11-10&to=2026-11-10")[2].decode()
        custom_bills = custom.split('id="purchase-bills"', 1)[1].split('id="purchase-weeks"', 1)[0]
        self.assertIn("TILL8122", custom_bills)
        self.assertNotIn("TILL8109", custom_bills)
        one = self.authed("GET", "/portal/purchases?period=month&supplier=Tully+Pies")[2].decode()
        self.assertIn('value="Tully Pies" checked', one)
        one_bills = one.split('id="purchase-bills"', 1)[1].split('id="purchase-weeks"', 1)[0]
        compare = one.split('id="purchase-compare"', 1)[1].split('id="purchase-bills"', 1)[0]
        summary = one.split('id="purchase-summary"', 1)[1].split('id="purchase-compare"', 1)[0]
        self.assertIn("TILL8122", one_bills)
        self.assertNotIn("578066285", one_bills)
        self.assertIn("Tully Pies", compare)
        self.assertNotIn("Bega Dairy", compare)
        self.assertIn("whole shop", one.split('id="purchase-weeks"', 1)[1])
        c = server.db()
        anchor = portal.anchor_day(c)
        _active, start, end = portal.period_bounds("month", None, None, anchor)
        rows = portal.bills_between(c, start, end, True, ["Tully Pies"])
        c.close()
        self.assertIn(portal.money(sum(row["inc_gst"] or 0 for row in rows)), summary)

        inv = self.authed("GET", "/portal/invoices?supplier=Bega+Dairy")[2].decode()
        listing = inv.split('id="invoice-list"', 1)[1]
        self.assertIn("Bega Dairy", listing)
        self.assertIn('href="https://example.com/pay/bega/577803222"', listing)
        self.assertNotIn("SMOKESTIX", listing)
        self.assertIn("Mark as paid", listing)
        c = server.db()
        unpaid_rows, _paid_rows = portal.invoice_lists(c, portal.today())
        c.close()
        bega = [row for row in unpaid_rows if row["supplier"] == "Bega Dairy"]
        owing = inv.split('id="unpaid-total"', 1)[1].split('id="overdue-total"', 1)[0]
        self.assertIn(portal.money(sum(row["amount_due"] or 0 for row in bega)), owing)

    def _drop_open_sales_day(self):
        c = server.db()
        c.execute("DELETE FROM portal_sales_days WHERE date='2026-11-11'")
        c.execute("DELETE FROM portal_sales_today")
        c.commit()
        c.close()

    def test_purchase_categories_match_the_bill_total(self):
        import portal_categories
        portal._ingest_hits.clear()
        self.login()
        self.ingest("purchases", load("purchases.json"))
        query = "view=category&period=custom&from=2026-09-08&to=2026-11-10"
        page = self.authed("GET", "/portal/purchases?" + query)[2].decode()
        self.assertIn('id="purchase-categories"', page)
        self.assertIn('id="category-total"', page)
        self.assertIn("United fuel direct debits", page)
        self.assertIn("$321.13", page)
        self.assertIn('class="cat-grid"', page)
        self.assertIn('class="section-tabs"', page)
        amounts = [Decimal(item) for item in re.findall(r'data-inc="([0-9.-]+)"', page)]
        total = Decimal(re.search(r'data-total="([0-9.-]+)"', page).group(1))
        self.assertEqual(sum(amounts, Decimal("0.00")), total)
        c = server.db()
        bills = portal.rows(c.execute(
            "SELECT inc_gst FROM portal_bills WHERE bill_date>='2026-09-08' AND bill_date<='2026-11-10'"
        ))
        c.close()
        self.assertEqual(total, portal._cents(sum(float(row["inc_gst"] or 0) for row in bills)))
        self.assertEqual(len(amounts), 8)
        self.assertGreater(Decimal(re.search(r'data-category="BBQ Gas" data-inc="([0-9.-]+)"', page).group(1)), 0)

        def detail(category):
            return self.authed("GET", "/portal/purchases?" + query + "&category=" + category)[2].decode().split('id="purchase-categories"', 1)[1]

        kitchen = detail("Kitchen")
        self.assertIn('class="cat-cards"', kitchen)
        self.assertIn("Tully Pies", kitchen)
        self.assertIn("BIDFOOD", kitchen)
        self.assertIn("Max Stocks", kitchen)
        self.assertNotIn("Smokemart", kitchen)
        tobacco = detail("Tobacco")
        self.assertIn("Smokemart", tobacco)
        self.assertIn("SMOKESTIX", tobacco)
        self.assertIn("CIGNAL", tobacco)
        drinks = detail("Drinks")
        self.assertIn("coca cola", drinks)
        self.assertIn("The Distributors Queensland", drinks)
        self.assertIn("Bega Dairy", detail("Dairy%2FGrocery"))
        self.assertIn("Lactalis", detail("Dairy%2FGrocery"))
        self.assertIn("CAMPBELLS CAIRNS", detail("Other"))
        self.assertIn("Elgas", detail("BBQ%20Gas"))
        self.assertNotIn("Elgas Limited", detail("Other"))
        self.assertEqual(portal_categories.supplier_category("Elgas Limited"), "BBQ Gas")
        self.assertEqual(portal_categories.classify_bill("CAMPBELLS CAIRNS", [
            {"description": "Swap & Go 8.5kg", "inc": 30},
        ], 30), {"BBQ Gas": Decimal("30.00")})
        self.assertEqual(portal_categories.classify_bill("Elgas Limited", [], 40, "Kitchen"), {"Kitchen": Decimal("40.00")})
        fuel = detail("Fuel")
        self.assertIn("MOTORPASS", fuel)
        self.assertIn("United fuel direct debits", fuel)
        one = self.authed("GET", "/portal/purchases?" + query + "&supplier=Tully+Pies")[2].decode()
        one_amounts = [Decimal(item) for item in re.findall(r'data-inc="([0-9.-]+)"', one)]
        one_total = Decimal(re.search(r'data-total="([0-9.-]+)"', one).group(1))
        self.assertEqual(sum(one_amounts, Decimal("0.00")), one_total)
        kitchen_only = Decimal(re.search(r'data-category="Kitchen" data-inc="([0-9.-]+)"', one).group(1))
        self.assertEqual(kitchen_only, one_total)
        self.assertGreater(one_total, 0)

        split = portal_categories.classify_bill("CAMPBELLS CAIRNS", [
            {"description": "Winfield Blue 20s", "accountName": "Purchases - Shop", "inc": 60},
            {"description": "Bega tasty cheese", "accountName": "Purchases - Shop", "inc": 40},
        ], 100)
        self.assertEqual(split["Tobacco"], Decimal("60.00"))
        self.assertEqual(split["Dairy/Grocery"], Decimal("40.00"))
        self.assertEqual(sum(split.values(), Decimal("0")), Decimal("100.00"))
        self.assertEqual(portal_categories.classify_bill("CAMPBELLS CAIRNS", [
            {"description": "Shop bits", "accountName": "Purchases - Fuel", "inc": 100},
        ], 110)["Fuel"], Decimal("110.00"))

        token = self.csrf_from(self.authed("GET", "/portal/purchases?" + query)[2].decode())
        body = urlencode({
            "csrf": token, "action": "set_category", "supplier": "coca cola", "category": "Kitchen",
            "back": query + "&category=Drinks",
        })
        status, hdrs, raw, _ = self.authed("POST", "/portal/purchases", body)
        self.assertEqual(status, 302, raw[:300])
        self.assertIn("ok=category", hdrs.get("Location", ""))
        self.assertEqual(self.ingest("purchases", load("purchases.json"))[0], 200)
        moved = detail("Kitchen")
        self.assertIn("coca cola", moved)
        self.assertNotIn("coca cola", detail("Drinks"))
        c = server.db()
        missing = c.execute(
            "SELECT COUNT(*) AS n FROM portal_bills WHERE bill_date>='2026-09-08' AND bill_date<='2026-11-10'"
        ).fetchone()["n"]
        c.close()
        self.assertIn(f'data-missing="{missing}"', page)
        self.assertIn("xero/raw/lines", page)

        sample = json.loads(json.dumps(load("purchases.json")))
        sample["lines"] = [{
            "supplier": "CAMPBELLS CAIRNS",
            "invoice": "SPLIT-1",
            "date": "2026-11-10",
            "LineItems": [
                {"Description": "Winfield Blue 25s", "ItemCode": "WIN25", "Quantity": 2, "AccountCode": "310", "LineAmount": 54.55, "TaxAmount": 5.45},
                {"Description": "Coca Cola 24 pack", "ItemCode": "COKE24", "Quantity": 1, "LineAmount": 27.27, "TaxAmount": 2.73},
                {"Description": "Chocolate block", "ItemCode": "CHOC", "Quantity": 4, "incGst": 20},
                {"Description": "Freight", "Quantity": 1, "LineAmount": 9.09, "TaxAmount": 0.91},
            ],
        }]
        sample["bills"].append([30, "2026-11-10", "SPLIT-1", 109.09, 120.0, "A", "2026-11-17", 120, 1.0, ""])
        self.assertEqual(self.ingest("purchases", sample)[0], 200)
        split = portal_categories.classify_bill("CAMPBELLS CAIRNS", portal_categories.parse_line_list(sample["lines"][0]["LineItems"]), 120)
        self.assertEqual(sum(split.values(), Decimal("0")), Decimal("120.00"))
        self.assertGreater(split["Tobacco"], Decimal("60"))
        self.assertIn("Drinks", split)
        self.assertIn("Confectionery/Snacks", split)
        tobacco_lines = detail("Tobacco")
        self.assertIn("Winfield Blue 25s", tobacco_lines)
        self.assertIn("SPLIT-1", tobacco_lines)
        self.assertIn("WIN25", tobacco_lines)
        drinks_lines = detail("Drinks")
        self.assertIn("Coca Cola 24 pack", drinks_lines)
        self.assertIn("SPLIT-1", drinks_lines)
        self.assertIn("Chocolate block", detail("Confectionery%2FSnacks"))
        fresh = self.authed("GET", "/portal/purchases?" + query)[2].decode()
        self.assertIn(f'data-missing="{missing}"', fresh)
        self.assertIn(f'data-bills="{missing + 1}"', fresh)
        token = self.csrf_from(self.authed("GET", "/portal/purchases?" + query + "&category=Tobacco")[2].decode())
        body = urlencode({
            "csrf": token, "action": "set_item", "item_code": "WIN25", "description": "Winfield Blue 25s",
            "category": "Kitchen", "back": query + "&category=Tobacco",
        })
        status, hdrs, raw, _ = self.authed("POST", "/portal/purchases", body)
        self.assertEqual(status, 302, raw[:300])
        self.assertEqual(self.ingest("purchases", sample)[0], 200)
        self.assertIn("Winfield Blue 25s", detail("Kitchen"))
        self.assertNotIn("Winfield Blue 25s", detail("Tobacco"))
        kept = self.authed("GET", "/portal/purchases?" + query + "&category=Kitchen")[2].decode()
        self.assertIn("Saved", kept)
        c = server.db()
        c.execute("DELETE FROM portal_bills WHERE invoice_no='SPLIT-1'")
        c.execute("DELETE FROM portal_item_categories")
        c.commit()
        c.close()

    def test_sales_vs_purchases_uses_department_file(self):
        import portal_vs
        portal._ingest_hits.clear()
        self.login()
        self.ingest("sales", load("sales.json"))
        self.ingest("purchases", load("purchases.json"))
        empty = self.authed("GET", "/portal/purchases?view=vs&period=custom&from=2026-11-10&to=2026-11-10")[2].decode()
        self.assertIn("Sales vs purchases", empty)
        self.assertIn("No department sales loaded yet.", empty)
        self.assertIn('id="vs-fuel"', empty)
        self.assertIn("United fuel direct debits", empty)
        day = date(2026, 11, 10)
        c = server.db()
        bills = portal.bills_between(c, day, day, False, [])
        sales = portal.sales_between(c, day, day)
        c.close()
        till = portal._cents(sum(float(row["total"] or 0) for row in sales))
        purchases = portal._cents(sum(float(row["inc_gst"] or 0) for row in bills))
        self.assertEqual(till, Decimal("15700.57"))
        self.assertIn(f'data-sales="{format(till, "f")}"', empty)
        self.assertIn(f'data-purchases="{format(purchases, "f")}"', empty)
        self.assertEqual(portal_vs.category_for({"masterGroup": "7400"}), "Kitchen")
        self.assertEqual(portal_vs.category_for({"group": "180013", "masterGroup": "1800"}), "Dairy/Grocery")
        self.assertEqual(portal_vs.category_for({"masterGroup": "9999", "name": "Mystery stall"}), "Other")
        self.assertEqual(portal_vs.category_for({"name": "BBQ Gas"}), "BBQ Gas")
        code, _, raw, _ = self.ingest("sales-by-department", load("sales-by-department.json"))
        self.assertEqual(code, 200, raw[:400])
        stored = json.loads(raw)
        self.assertEqual(stored["days"], 1)
        self.assertEqual(stored["rows"], 8)
        page = self.authed("GET", "/portal/purchases?view=vs&period=custom&from=2026-11-10&to=2026-11-10")[2].decode()
        self.assertNotIn("No department sales loaded yet.", page)
        self.assertIn("BBQ Gas", page.split('id="sales-vs"', 1)[1])
        self.assertIn(f'data-sales="{format(till, "f")}"', page)
        self.assertIn(f'data-purchases="{format(purchases, "f")}"', page)
        self.assertNotIn('id="vs-unallocated"', page)
        self.assertIn('class="vs-cards"', page)
        filtered = self.authed("GET", "/portal/purchases?view=vs&period=custom&from=2026-11-10&to=2026-11-10&supplier=Tully+Pies")[2].decode()
        self.assertIn('id="vs-supplier-note"', filtered)
        self.assertIn(f'data-sales="{format(till, "f")}"', filtered)
        self.assertNotEqual(
            re.search(r'data-purchases="([0-9.]+)"', filtered).group(1),
            format(purchases, "f"),
        )
        self.assertEqual(self.ingest("sales-by-department", {"basis": "SaleType 1", "days": [{"date": "2026-11-10", "rows": []}]})[0], 400)
        code, _, raw, _ = self.ingest("sales-by-department", load("sales-by-department.json"))
        self.assertEqual(code, 200, raw[:200])
        c = server.db()
        n = c.execute("SELECT COUNT(*) AS n FROM portal_dept_sales WHERE sale_date='2026-11-10'").fetchone()["n"]
        c.close()
        self.assertEqual(n, 8)

    def test_sales_today_hourly_and_nightly_wins(self):
        portal._ingest_hits.clear()
        self.login()
        self.addCleanup(self._drop_open_sales_day)
        self.ingest("sales", load("sales.json"))
        payload = {
            "date": "2026-11-11",
            "asOf": "2026-11-11T15:04:00+10:00",
            "receipts": 12,
            "totalIncGst": 3456.78,
            "shopIncGst": 1000.00,
            "fuelIncGst": 2456.78,
            "byHour": [{"hour": 15, "receipts": 4, "totalIncGst": 800}],
            "topItems": [{"code": "804040", "description": "Bacon egg muffin", "qty": 3, "incGst": 24}],
            "tenders": [{"name": "Cash", "count": 2, "amount": 40}],
        }
        code, _, raw, _ = self.ingest("sales-today", payload)
        self.assertEqual(code, 200, raw[:300])
        stored = json.loads(raw)
        self.assertEqual(stored["dataset"], "sales-today")
        self.assertEqual(stored["date"], "2026-11-11")
        self.assertEqual(stored["receipts"], 12)
        again = dict(payload)
        again["totalIncGst"] = 3500
        again["receipts"] = 13
        again.pop("topItems")
        code, _, raw, _ = self.ingest("sales-today", again)
        self.assertEqual(code, 200, raw[:300])
        page = self.authed("GET", "/portal")[2].decode()
        card = page.split('id="today-so-far"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Updated 15:04", card)
        self.assertIn("$3,500.00", card)
        self.assertIn('id="today-compare"', card)
        self.assertIn("3pm", card)
        self.assertNotIn("Bacon egg muffin", card)
        self.assertIn("Cash", card)
        c = server.db()
        before = c.execute("SELECT total FROM portal_sales_days WHERE date='2026-11-10'").fetchone()["total"]
        c.execute(
            """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
               VALUES('2026-11-11',4000,1500,2500,10,0.1,1,0,1,100,'2026-11-11')"""
        )
        c.commit()
        c.close()
        closed = self.authed("GET", "/portal")[2].decode().split('id="today-so-far"', 1)[1].split("</section>", 1)[0]
        self.assertIn("rolled off", closed)
        self.assertNotIn("$3,500.00", closed)
        nxt = dict(payload)
        nxt["date"] = "2026-11-12"
        nxt["asOf"] = "2026-11-12T09:15:00+10:00"
        nxt["totalIncGst"] = 111.11
        code, _, raw, _ = self.ingest("sales-today", nxt)
        self.assertEqual(code, 200, raw[:200])
        rolled = self.authed("GET", "/portal")[2].decode()
        card = rolled.split('id="today-so-far"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Updated 09:15", card)
        self.assertIn("$111.11", card)
        self.assertIn('data-date="2026-11-12"', rolled)
        self.assertEqual(self.ingest("sales-today", {"date": "2026-11-11"})[0], 400)
        c = server.db()
        self.assertEqual(c.execute("SELECT total FROM portal_sales_days WHERE date='2026-11-10'").fetchone()["total"], before)
        c.close()

    def test_daily_summary_keeps_overview_month_figures(self):
        portal._ingest_hits.clear()
        self.login()
        for name in ("sales", "fuel-commission", "fuel-dips", "invoices", "purchases"):
            code, _, raw, _ = self.ingest(name, load(name + ".json"))
            self.assertEqual(code, 200, raw[:300])
        c = server.db()
        c.execute("DELETE FROM hotbox_items WHERE date='2026-11-10'")
        c.execute("DELETE FROM audit WHERE date='2026-11-10'")
        c.commit()
        through = portal.data_through(c)
        c.close()
        home = self.authed("GET", "/portal")[2].decode()
        self.assertIn('id="day-glance"', home)
        self.assertIn("/portal/day?date=2026-11-10", home)
        self.assertIn("/portal/day?date=2026-11-11", home)
        self.assertIn("Fuel vs shop", home)
        self.assertIn("AI insights", home)
        self.assertIn('id="month-lines"', home)
        self.assertIn('id="last-year"', home)
        self.assertIn('id="overview-exceptions"', home)
        self.assertNotIn("<h2>Daily sales</h2>", home)
        opened = self.authed("GET", "/portal/day")[2].decode()
        self.assertIn(portal.fmt_date(through), opened)
        self.assertIn('href="/portal/day" aria-current="page"', opened)
        day = self.authed("GET", "/portal/day?date=2026-11-10")[2].decode()
        self.assertIn("<h2>Daily sales</h2>", day)
        self.assertIn("Previous day", day)
        self.assertIn("Next day", day)
        self.assertIn('value="2026-11-10"', day)
        self.assertIn("Tully Pies", day.split('id="day-invoices"', 1)[1])
        self.assertIn("TILL8122", day.split('id="day-invoices"', 1)[1])
        self.assertIn("Unleaded", day.split('id="day-dips"', 1)[1])
        self.assertIn("No staff hours for this day.", day.split('id="day-hours"', 1)[1])
        self.assertIn("No closing checklist or food activity for this day.", day.split('id="day-activity"', 1)[1])
        bad = self.authed("GET", "/portal/day?date=nope")[2].decode()
        self.assertIn("YYYY-MM-DD", bad)

    def test_product_supplier_survives_ingest(self):
        portal._ingest_hits.clear()
        self.login()
        self.assertEqual(self.ingest("product-search", load("product-search.json"))[0], 200)
        self.assertEqual(self.ingest("purchases", load("purchases.json"))[0], 200)
        self.assertEqual(self.ingest("invoices", load("invoices.json"))[0], 200)
        self.assertEqual(self.ingest("stock-movements", load("stock-movements.json"))[0], 200)
        self.assertEqual(portal._supplier_from_invoice([("2026-01-01", "A"), ("2026-01-02", "B")]), "")
        self.assertEqual(
            portal._supplier_from_invoice([("2026-01-01", "Tully Pies"), ("2026-02-01", "tully pies")]),
            "tully pies",
        )

        def supplier_block(page, code):
            return page.split(f'id="supplier-{code}"', 1)[1].split("</form>", 1)[0]

        def post(path, fields):
            page = self.authed("GET", path)[2].decode()
            fields = dict(fields)
            fields["csrf"] = self.csrf_from(page)
            target = path.split("?", 1)[0]
            return self.authed("POST", target, urlencode(fields))

        try:
            road = self.authed("GET", "/portal/products?dept=Roadhouse")[2].decode()
            hinted = supplier_block(road, "804040")
            self.assertIn("Tully Pies", hinted)
            self.assertIn('class="pill">Suggested', hinted)
            self.assertIn('value="Tully Pies"', hinted)
            self.assertIn('placeholder="Search suppliers"', road)
            self.assertIn('data-supplier="Unassigned"', road)
            self.assertIn("Print list", road)
            self.assertIn('id="known-suppliers"', road)
            self.assertNotIn("test-ingest-key", road)
            self.assertNotIn(PASSWORD, road)

            grocery = self.authed("GET", "/portal/products?dept=Grocery&supplier=Unassigned")[2].decode()
            self.assertIn("ARNOTTS SHAPES", grocery.split('id="dept-products"', 1)[1])
            missed = self.authed("GET", "/portal/products?dept=Roadhouse&supplier=Unassigned")[2].decode()
            self.assertNotIn("BACON EGG MUFFIN", missed.split('id="dept-products"', 1)[1])

            self.assertEqual(self.ingest("stock-movements", {"asOf": "2026-11-11", "movements": [
                {"code": "804040", "date": "2026-11-11", "source": "supplier-invoice", "sold": 0, "received": 1, "reference": "577803222"},
            ]})[0], 200)
            later = supplier_block(self.authed("GET", "/portal/products?dept=Roadhouse")[2].decode(), "804040")
            self.assertIn("Bega Dairy", later)
            self.assertIn('class="pill">Suggested', later)
            self.assertNotIn('value="Tully Pies"', later)

            status, hdrs, _, _ = post("/portal/products?dept=Roadhouse", {
                "action": "set_supplier", "code": "804040", "supplier": "Yamagishism",
                "back": "https://evil.example/phish",
            })
            self.assertEqual(status, 302, hdrs)
            self.assertTrue(hdrs.get("Location", "").startswith("/portal/products"))
            self.assertNotIn("evil", hdrs.get("Location", ""))
            saved = self.authed("GET", "/portal/products?dept=Roadhouse")[2].decode()
            block = supplier_block(saved, "804040")
            self.assertIn('value="Yamagishism"', block)
            self.assertNotIn('class="pill">Suggested', block)
            self.assertIn("Invoices suggest Bega Dairy", block)
            self.assertIn('value="Yamagishism"', saved)

            for dataset, payload in (
                ("product-search", load("product-search.json")),
                ("purchases", load("purchases.json")),
                ("invoices", load("invoices.json")),
                ("stock-movements", load("stock-movements.json")),
            ):
                self.assertEqual(self.ingest(dataset, payload)[0], 200)
            c = server.db()
            row = c.execute("SELECT supplier FROM portal_product_suppliers WHERE code='804040'").fetchone()
            c.close()
            self.assertEqual(row["supplier"], "Yamagishism")
            kept = supplier_block(self.authed("GET", "/portal/products?dept=Roadhouse")[2].decode(), "804040")
            self.assertIn('value="Yamagishism"', kept)
            self.assertNotIn('class="pill">Suggested', kept)
            c = server.db()
            c.execute("DELETE FROM portal_stock_movements WHERE move_date='2026-11-11'")
            c.commit()
            c.close()

            one = self.authed("GET", "/portal/products?dept=Roadhouse&supplier=Yamagishism")[2].decode()
            self.assertIn("BACON EGG MUFFIN", one.split('id="dept-products"', 1)[1])
            other = self.authed("GET", "/portal/products?dept=Roadhouse&supplier=Bega+Dairy")[2].decode()
            self.assertNotIn("BACON EGG MUFFIN", other.split('id="dept-products"', 1)[1])
            grouped = self.authed("GET", "/portal/products?dept=Roadhouse&arrange=supplier")[2].decode()
            self.assertIn('class="supplier-head"', grouped)
            self.assertIn("Yamagishism", grouped.split('class="supplier-head"', 1)[1].split("</tr>", 1)[0])

            status, hdrs, _, _ = post("/portal/products?dept=Roadhouse", {
                "action": "set_supplier", "code": "804040", "supplier": "",
                "back": "dept=Roadhouse&period=month",
            })
            self.assertEqual(status, 302, hdrs)
            self.assertIn("dept=Roadhouse", hdrs.get("Location", ""))
            self.assertIn("ok=supplier", hdrs.get("Location", ""))
            cleared = supplier_block(self.authed("GET", hdrs["Location"])[2].decode(), "804040")
            self.assertIn("Tully Pies", cleared)
            self.assertIn('class="pill">Suggested', cleared)

            for code, day in (("804040", "2026-11-01"), ("10000", "2026-11-01")):
                status, hdrs, body, _ = post("/portal/stock", {
                    "action": "set_count", "code": code, "qty": "4",
                    "baseline_date": day, "baseline_time": "23:59", "note": "supplier-test",
                })
                self.assertEqual(status, 302, body[:200])
            stock = self.authed("GET", "/portal/stock")[2].decode()
            self.assertIn('id="stock-scan"', stock)
            self.assertIn("Scan barcode", stock)
            self.assertIn("Print list", stock)
            self.assertIn('data-supplier-filter', stock)
            stock_hint = supplier_block(stock, "804040")
            self.assertIn("Tully Pies", stock_hint)
            self.assertIn('class="pill">Suggested', stock_hint)
            shapes = supplier_block(stock, "10000")
            self.assertIn("Unassigned", shapes)

            status, hdrs, _, _ = post("/portal/stock", {
                "action": "set_supplier", "code": "10000", "supplier": "Woolworths",
                "back": "filter=all",
            })
            self.assertEqual(status, 302, hdrs)
            self.assertTrue(hdrs.get("Location", "").startswith("/portal/stock"))
            both = self.authed("GET", "/portal/stock?supplier=Woolworths&supplier=Unassigned")[2].decode()
            self.assertIn('id="stock-10000"', both)
            self.assertNotIn('id="stock-804040"', both)
            named = self.authed("GET", "/portal/stock?sort=name")[2].decode()
            self.assertLess(named.index('id="stock-10000"'), named.index('id="stock-804040"'))
            by_supplier = self.authed("GET", "/portal/stock?sort=supplier")[2].decode()
            self.assertLess(by_supplier.index('id="stock-804040"'), by_supplier.index('id="stock-10000"'))
            self.assertIn('class="supplier-head"', by_supplier)
            api = json.loads(self.request("GET", "/api/portal/stock", headers={"Authorization": "Bearer test-ingest-key"})[2])
            shapes_api = next(row for row in api["products"] if row["code"] == "10000")
            muffin_api = next(row for row in api["products"] if row["code"] == "804040")
            self.assertEqual(shapes_api["supplier"], "Woolworths")
            self.assertEqual(shapes_api["supplierSource"], "manual")
            self.assertEqual(muffin_api["supplier"], "Tully Pies")
            self.assertEqual(muffin_api["supplierSource"], "suggested")

            bad = post("/portal/stock", {
                "action": "set_supplier", "code": "10000", "supplier": "4111111111111111", "back": "filter=all",
            })
            self.assertEqual(bad[0], 400)
            self.assertIn("card", bad[2].decode().lower())
            c = server.db()
            still = c.execute("SELECT supplier FROM portal_product_suppliers WHERE code='10000'").fetchone()["supplier"]
            c.close()
            self.assertEqual(still, "Woolworths")
            unknown = post("/portal/products", {"action": "set_supplier", "code": "NO-SUCH", "supplier": "Bega Dairy"})
            self.assertEqual(unknown[0], 400)

            status, hdrs, _, _ = post("/portal/stock", {
                "action": "add_manual", "name": "Order sauce", "code": "SUP1", "barcode": "", "group": "Kitchen",
                "supplier": "Bega Dairy", "qty": "2", "baseline_date": "2026-11-01", "baseline_time": "23:59",
            })
            self.assertEqual(status, 302, hdrs)
            status, hdrs, _, _ = post("/portal/stock?edit=SUP1", {
                "action": "edit_manual", "old_code": "SUP1", "code": "SUP2", "name": "Order sauce",
                "barcode": "", "group": "Kitchen", "supplier": "Bega Dairy",
            })
            self.assertEqual(status, 302, hdrs)
            c = server.db()
            moved = c.execute("SELECT supplier FROM portal_product_suppliers WHERE code='SUP2'").fetchone()
            left = c.execute("SELECT supplier FROM portal_product_suppliers WHERE code='SUP1'").fetchone()
            c.close()
            self.assertEqual(moved["supplier"], "Bega Dairy")
            self.assertIsNone(left)
            detail = self.authed("GET", "/portal/products?product=804040")[2].decode()
            self.assertIn('id="supplier-804040"', detail.split('id="product-804040"', 1)[1])
            self.assertIn('id="stock-scan"', self.authed("GET", "/portal/stock")[2].decode())
        finally:
            self.ingest("stock-movements", load("stock-movements.json"))
            c = server.db()
            c.execute("DELETE FROM portal_product_suppliers")
            c.execute("DELETE FROM portal_stock_counts WHERE note='supplier-test'")
            c.execute("DELETE FROM portal_stock_movements WHERE move_date='2026-11-11'")
            for code in ("SUP1", "SUP2"):
                c.execute("DELETE FROM portal_stock_items WHERE code=?", (code,))
                c.execute("DELETE FROM portal_stock_counts WHERE code=?", (code,))
                c.execute("DELETE FROM portal_stock_movements WHERE code=?", (code,))
                c.execute("DELETE FROM portal_stock_audit WHERE code=?", (code,))
            c.commit()
            c.close()

    def test_last_year_plu_comparison(self):
        """November 2025 from the PLU report, and a month with nothing stored."""
        import portal_compare
        portal._ingest_hits.clear()
        self.login()
        self.addCleanup(self._restore_ly_plu)

        c = server.db()
        raw = c.execute("SELECT payload FROM portal_ly_plu WHERE month='2025-11'").fetchone()["payload"]
        c.close()
        stored = json.loads(raw)
        self.assertEqual(stored["totalInc"], 397328.81)
        self.assertEqual(stored["totalEx"], 368303.31)
        self.assertEqual(stored["shopInc"], 184188.71)
        self.assertEqual(stored["fuelInc"], 213140.10)
        self.assertEqual(stored["fuelLitres"], 115281.947)
        self.assertEqual(stored["days"], 30)
        grades = {row["grade"]: row for row in stored["fuelGrades"]}
        self.assertEqual(grades["DIS"]["salesInc"], 125029.59)
        self.assertEqual(grades["DIS"]["litres"], 66848.947)
        self.assertEqual(grades["ULP"]["salesInc"], 72443.88)
        self.assertEqual(grades["ULP"]["litres"], 40269.06)
        self.assertEqual(grades["P95"]["salesInc"], 15666.63)
        self.assertEqual(grades["P95"]["litres"], 8163.94)
        departments = {row["name"]: row["salesInc"] for row in stored["departments"]}
        self.assertEqual(departments["Roadhouse"], 64707.18)
        self.assertEqual(departments["Beverages"], 55078.72)
        self.assertEqual(departments["Tobacco"], 35896.78)
        self.assertEqual(departments["Confectionery"], 5406.36)
        self.assertEqual(departments["Ice Cream"], 3866.61)
        self.assertEqual(departments["Cafe"], 3167.47)
        self.assertEqual(departments["Ice"], 2420.15)
        self.assertAlmostEqual(sum(departments.values()), 397328.81, places=2)
        self.assertNotEqual(departments["Confectionery"], 5445.23)

        self.assertEqual(self.ingest("last-year-plu", {"month": "2025-10", "totalInc": 1}, key="nope")[0], 401)
        self.assertEqual(self.ingest("last-year-plu", {"months": [{"month": "2025-13", "totalInc": 1}]})[0], 400)
        self.assertEqual(self.ingest("last-year-plu", {"month": "2025-10", "months": [{"month": "2025-10"}]})[0], 400)
        pan = "4111111111111111"
        leaked = self.ingest("last-year-plu", {"month": "2025-10", "totalInc": 1, "note": pan})
        self.assertEqual(leaked[0], 400)
        self.assertNotIn(pan.encode(), leaked[2])
        self.assertEqual(self.ingest("last-year-plu", {"month": "2025-10", "totalInc": 1, "gp": 1})[0], 400)

        self.assertEqual(self.ingest("sales", load("sales.json"))[0], 200)
        self.assertEqual(self.ingest("fuel-commission", load("fuel-commission.json"))[0], 200)
        c = server.db()
        report = portal_compare.build(c, date(2026, 11, 1))
        c.close()
        self.assertTrue(report["loaded"])
        self.assertEqual(report["daysThis"], 10)
        self.assertEqual(report["daysLast"], 30)
        by_key = {row["key"]: row for row in report["rows"]}
        self.assertEqual(by_key["total"]["this"], Decimal("167270.80"))
        self.assertEqual(by_key["total"]["full"], Decimal("397328.81"))
        self.assertEqual(by_key["total"]["same"], portal_compare.prorate("397328.81", 10, 30))
        self.assertEqual(by_key["shop"]["full"], Decimal("184188.71"))
        self.assertEqual(by_key["fuel"]["full"], Decimal("213140.10"))
        self.assertEqual(by_key["dis"]["full"], Decimal("125029.59"))
        self.assertEqual(by_key["ulp"]["full"], Decimal("72443.88"))
        self.assertEqual(by_key["p95"]["full"], Decimal("15666.63"))
        self.assertEqual(by_key["dept-roadhouse"]["full"], Decimal("64707.18"))
        self.assertEqual(by_key["dept-roadhouse"]["this"], Decimal("21621.95"))
        self.assertNotIn("dept-confectionery-group-7", by_key)
        self.assertEqual(by_key["dept-confectionery"]["full"], Decimal("5406.36"))

        page = self.authed("GET", "/portal")[2].decode()
        section = page.split('id="year-compare"', 1)[1].split("</section>", 1)[0]
        self.assertIn("November 2026 vs November 2025", section)
        self.assertIn('value="2026-11"', section)
        self.assertIn("daily average", section)
        self.assertIn("10 loaded days", section)
        self.assertIn("compare-cards", section)
        self.assertIn("compare-wrap", section)
        for amount in (
            "397328.81", "213140.10", "184188.71", "125029.59", "72443.88", "15666.63",
            "64707.18", "55078.72", "35896.78", "5406.36", "3866.61", "3167.47", "2420.15",
            "167270.80",
        ):
            self.assertIn(portal.money(amount), section)
        self.assertIn(portal.litres("115281.947"), section)
        self.assertIn(portal.litres("66848.947"), section)
        self.assertIn(portal.money(by_key["total"]["same"]), section)
        self.assertIn(portal.money(by_key["dept-roadhouse"]["same"]), section)
        self.assertIn("% above", section)
        self.assertNotIn("Last year not loaded yet", section)
        self.assertNotIn("$5,445.23", section)

        september = self.authed("GET", "/portal?compare=2026-09")[2].decode()
        empty = september.split('id="year-compare"', 1)[1].split("</section>", 1)[0]
        self.assertIn("September 2026 vs September 2025", empty)
        self.assertIn("Last year not loaded yet", empty)
        self.assertIn("September 2025", empty)
        self.assertNotIn("$0.00", empty)
        self.assertNotIn("0.00 L", empty)
        self.assertIn("November 2026 · month-end projection", september)

        october = self.authed("GET", "/portal?period=lastmonth")[2].decode()
        oct_section = october.split('id="year-compare"', 1)[1].split("</section>", 1)[0]
        self.assertIn("October 2026 vs October 2025", oct_section)
        self.assertIn("Last year not loaded yet", oct_section)
        same = oct_section.split('id="yc-total-same"', 1)[1].split("</div>", 1)[0]
        self.assertNotIn("$0.00", same)
        self.assertNotIn("0.00 L", same)

        code, _, raw, _ = self.ingest("last-year-plu", {
            "month": "2025-10", "days": 31, "totalInc": 100, "shopInc": 40, "fuelInc": 60,
            "fuelLitres": 10, "source": "test sheet",
            "fuelGrades": [{"grade": "DIS", "name": "Diesel", "litres": 6, "salesInc": 30}],
            "departments": [{"name": "Roadhouse", "salesInc": 25}],
        })
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["months"], 1)
        c = server.db()
        still = json.loads(c.execute("SELECT payload FROM portal_ly_plu WHERE month='2025-11'").fetchone()["payload"])
        oct_row = json.loads(c.execute("SELECT payload FROM portal_ly_plu WHERE month='2025-10'").fetchone()["payload"])
        c.close()
        self.assertEqual(still["totalInc"], 397328.81)
        self.assertEqual(oct_row["totalInc"], 100)
        self.assertEqual(oct_row["shopInc"], 40)

        self.ingest("last-year-plu", {"month": "2025-11", "days": 30, "totalInc": 1, "shopInc": 1, "fuelInc": 1})
        c = server.db()
        portal_compare.seed(c)
        c.commit()
        kept = json.loads(c.execute("SELECT payload FROM portal_ly_plu WHERE month='2025-11'").fetchone()["payload"])
        october_kept = json.loads(c.execute("SELECT payload FROM portal_ly_plu WHERE month='2025-10'").fetchone()["payload"])
        c.close()
        self.assertEqual(kept["totalInc"], 1)
        self.assertEqual(october_kept["totalInc"], 100)

        compared = self.authed("GET", "/portal?period=lastmonth")[2].decode()
        oct_now = compared.split('id="year-compare"', 1)[1].split("</section>", 1)[0]
        self.assertIn(portal.money(100), oct_now)
        self.assertNotIn("Last year not loaded yet", oct_now)
        self.assertIn("daily average", oct_now)

    def _restore_ly_plu(self):
        import portal_compare
        c = server.db()
        try:
            c.execute("DELETE FROM portal_ly_plu")
            c.execute("DELETE FROM portal_meta WHERE k='last-year-plu'")
            c.execute("DELETE FROM portal_snapshots WHERE dataset='last-year-plu'")
            c.commit()
            portal_compare.seed(c)
            c.commit()
        finally:
            c.close()

    def test_xero_pnl_page(self):
        """Till and Bopple income, Xero costs, and contract hours, without counting Xero wages twice."""
        from datetime import date
        from decimal import Decimal
        sys.path.insert(0, str(ROOT / "tools"))
        import xero_pnl
        import portal_pnl
        portal._ingest_hits.clear()
        self.login()
        cleanup = {"online_existed": True}

        def _cleanup_pnl():
            c = server.db()
            try:
                c.execute("DELETE FROM portal_sales_days WHERE date>='2026-02-01' AND date<'2026-04-01'")
                c.execute("DELETE FROM portal_online_days WHERE date>='2026-02-01' AND date<'2026-04-01'")
                if not cleanup["online_existed"]:
                    c.execute("DELETE FROM portal_meta WHERE k='online-orders'")
                    c.execute("DELETE FROM portal_snapshots WHERE dataset='online-orders'")
                c.commit()
            finally:
                c.close()

        self.addCleanup(_cleanup_pnl)
        home = self.authed("GET", "/portal/pnl")[2].decode()
        self.assertEqual(self.authed("GET", "/portal/pnl")[0], 200)
        period = home.split('id="pnl-period"', 1)[1].split("</p>", 1)[0]
        self.assertIn("month to date", period)
        self.assertIn("11 Nov 2026", period)
        self.assertIn('id="xero-pnl-empty"', home)
        self.assertIn("Xero P&L not loaded yet", home)
        self.assertIn("Xero purchases are by bill date, not stock used.", home)
        self.assertIn('href="/portal/pnl"', home)
        self.assertIn("Profit &amp; Loss", home)
        overview = self.authed("GET", "/portal")[2].decode()
        self.assertIn('href="/portal/pnl"', overview)
        later = self.authed("GET", "/portal/pnl?month=2026-12")[2].decode()
        self.assertIn("Choose a month from 2024 through this month.", later)
        denied = self.ingest("xero-pnl", {"month": "2026-08", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": 1},
        ]}, key="nope")
        self.assertEqual(denied[0], 401)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-13", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": 1},
        ]})[0], 400)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-08", "accounts": []})[0], 400)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-08", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": 1},
            {"section": "Less Cost of Sales", "accountName": "Purchases - Shop", "accountId": "fuel", "amount": 2},
        ]})[0], 400)
        self.assertEqual(self.ingest("xero-pnl", {
            "month": "2026-08", "account": "000111",
            "accounts": [{"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": 1}],
        })[0], 400)
        pan = "4111111111111111"
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-08", "accounts": [
            {"section": "Less Cost of Sales", "accountName": pan, "accountId": "fuel", "amount": 1},
        ]})[0], 400)
        code, _, raw, _ = self.ingest("xero-pnl", {"month": "2026-06", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "<b>Fuel</b>", "accountId": "fuel", "amount": 1},
        ]})
        self.assertEqual(code, 200, raw)
        escaped = self.authed("GET", "/portal/pnl?month=2026-06")[2].decode()
        self.assertIn("&lt;b&gt;Fuel&lt;/b&gt;", escaped)
        self.assertNotIn("<b>Fuel</b>", escaped)

        code, _, raw, _ = self.ingest("xero-pnl", {"month": "2026-02", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": 800},
            {"section": "Less Cost of Sales", "accountName": "Purchases - Shop", "accountId": "shop", "amount": 400},
            {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean", "amount": 50},
            {"section": "Less Operating Expenses", "accountName": "Wages and Salaries", "accountId": "wages", "amount": 200},
            {"section": "Less Operating Expenses", "accountName": "Superannuation", "accountId": "super", "amount": 24},
        ]})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["accounts"], 5)
        replaced = self.ingest("xero-pnl", {"month": "2026-05", "accounts": [
            {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean", "amount": 9},
            {"section": "Less Operating Expenses", "accountName": "Freight", "accountId": "freight", "amount": 1},
        ]})
        self.assertEqual(json.loads(replaced[2])["accounts"], 2)
        again = self.ingest("xero-pnl", {"month": "2026-05", "accounts": [
            {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean", "amount": 4},
        ]})
        self.assertEqual(json.loads(again[2])["accounts"], 1)
        code, _, raw, _ = self.ingest("xero-pnl", {"month": "2026-03", "accounts": [
            {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean", "amount": 10},
        ]})
        self.assertEqual(code, 200, raw)
        sample = xero_pnl.ingest_data((ROOT / "tools" / "fixtures" / "xero-pnl-oct-2026-sample.txt").read_text(), "2026-10")
        code, _, raw, _ = self.ingest("xero-pnl", sample)
        self.assertEqual(code, 200, raw)
        stored = json.loads(raw)
        self.assertEqual(stored["dataset"], "xero-pnl")
        self.assertEqual(stored["month"], "2026-10")
        self.assertEqual(stored["accounts"], 13)

        c = server.db()
        try:
            names = [row["account_name"] for row in c.execute(
                "SELECT account_name FROM portal_xero_pnl WHERE month='2026-10'"
            )]
            self.assertEqual(len(names), 13)
            for skipped in ("Gross Profit", "Net Profit", "Total Cost of Sales", "Total Operating Expenses"):
                self.assertNotIn(skipped, names)
            kept = c.execute("SELECT amount FROM portal_xero_pnl WHERE month='2026-05'").fetchone()
            self.assertEqual(kept["amount"], 4)
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM portal_xero_pnl WHERE month='2026-02'").fetchone()["n"], 5)
            c.execute("DELETE FROM portal_sales_days WHERE date>='2026-02-01' AND date<'2026-04-01'")
            c.execute("DELETE FROM portal_online_days WHERE date>='2026-02-01' AND date<'2026-04-01'")
            online_existed = bool(portal.meta_get(c, "online-orders").get("asOf"))
            cleanup["online_existed"] = online_existed
            if not online_existed:
                portal.meta_set(c, "online-orders", {"asOf": "2026-02-16", "source": "test"})
            now = portal.stamp()
            c.execute(
                """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                   VALUES('2026-02-16',3300,1100,2200,0,0,1,0,1,0,'2026-02-16')"""
            )
            c.execute(
                """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                   VALUES('2026-03-09',330,110,220,0,0,1,0,1,0,'2026-03-09')"""
            )
            c.execute(
                """INSERT INTO portal_online_days(date,orders,total,fees,refunds,net,source_as_of)
                   VALUES('2026-02-16',1,110,0,0,110,'2026-02-16')"""
            )
            person = portal.one(c.execute(
                "INSERT INTO portal_people(name,active,created_at,updated_at) VALUES('Alex',1,?,?) RETURNING id",
                (now, now),
            ))
            for work_date in ("2026-02-02", "2026-03-02"):
                c.execute(
                    """INSERT INTO portal_roster(person_id,work_date,start_time,finish_time,break_minutes,notes,hours,created_at,updated_at,created_by,updated_by)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (person["id"], work_date, "09:00", "17:00", 0, "", 8, now, now, "astron", "astron"),
                )
            contractor = portal.one(c.execute(
                "INSERT INTO portal_contractors(name,hourly_rate,active,created_at,updated_at) VALUES('Pat',40,1,?,?) RETURNING id",
                (now, now),
            ))
            c.execute(
                """INSERT INTO portal_contract_entries(contractor_id,work_date,hours,hourly_rate,flat_amount,cost,notes,created_at,updated_at,created_by,updated_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (contractor["id"], "2026-02-10", None, None, 80, 80, "", now, now, "astron", "astron"),
            )
            c.commit()
        finally:
            c.close()
        self.assertEqual(self.ingest("pay-rates", {"asOf": "2026-08-31", "employees": [
            {"name": "Alex", "ordinary": 32, "saturday": 48, "sunday": 64, "publicHoliday": 80, "superRate": 0.12},
        ]})[0], 200)

        c = server.db()
        try:
            august = portal_pnl.build(c, date(2026, 2, 1), date(2026, 11, 11))
            september = portal_pnl.build(c, date(2026, 3, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(august["fuel"], Decimal("2000.00"))
        self.assertEqual(august["shop"], Decimal("1000.00"))
        self.assertEqual(august["online"], Decimal("100.00"))
        self.assertEqual(august["income"], Decimal("3100.00"))
        self.assertEqual(august["cost"], Decimal("1200.00"))
        self.assertEqual(august["gross"], Decimal("1900.00"))
        self.assertEqual(august["gp_pct"], Decimal("61.3"))
        self.assertIsNone(august["portal_wages"])
        self.assertEqual(august["wage_mode"], "xero")
        self.assertEqual(august["contract"], Decimal("80.00"))
        self.assertEqual(august["expenses"], Decimal("354.00"))
        self.assertEqual(august["rent"], Decimal("0.00"))
        self.assertEqual(august["rent_days"], 0)
        self.assertEqual(august["net"], Decimal("1546.00"))
        self.assertEqual(august["margin"], Decimal("49.9"))
        self.assertFalse(august["prev_loaded"])
        self.assertEqual(september["income"], Decimal("300.00"))
        self.assertEqual(september["online"], Decimal("0.00"))
        self.assertEqual(september["cost"], Decimal("0.00"))
        self.assertEqual(september["gross"], Decimal("300.00"))
        self.assertEqual(september["portal_wages"], Decimal("286.72"))
        self.assertEqual(september["contract"], Decimal("0.00"))
        self.assertEqual(september["expenses"], Decimal("296.72"))
        self.assertEqual(september["net"], Decimal("3.28"))
        self.assertEqual(september["margin"], Decimal("1.1"))
        self.assertTrue(september["prev_loaded"])

        august_page = self.authed("GET", "/portal/pnl?month=2026-02")[2].decode()
        august_period = august_page.split('id="pnl-period"', 1)[1].split("</p>", 1)[0]
        self.assertNotIn("month to date", august_period)
        self.assertIn("February 2026", august_period)
        self.assertIn("January 2026", august_page)
        fuel = august_page.split('id="pnl-fuel"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$2,000.00", fuel)
        shop = august_page.split('id="pnl-shop"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$1,000.00", shop)
        online = august_page.split('id="pnl-online"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$100.00", online)
        gross = august_page.split('id="pnl-gross"', 1)[1].split('id="pnl-net"', 1)[0]
        self.assertIn("$1,900.00", gross)
        self.assertIn("61.3%", gross)
        net = august_page.split('id="pnl-net"', 1)[1].split('id="pnl-statement"', 1)[0]
        self.assertIn("$1,546.00", net)
        contract = august_page.split('id="pnl-contract"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$80.00", contract)
        self.assertIn("Not in Xero", contract)
        self.assertNotIn('id="pnl-rent"', august_page)
        self.assertNotIn('id="pnl-rent-fuel"', august_page)
        self.assertIn("Wages and Salaries", august_page)
        self.assertNotIn("$286.72", august_page)
        self.assertNotIn('id="pnl-portal-wages"', august_page)
        self.assertIn('id="pnl-prev-missing"', august_page)
        self.assertIn("Xero P&L not loaded yet", august_page.split('id="pnl-prev-missing"', 1)[1].split("</p>", 1)[0])
        self.assertIn("Purchases - Fuel", august_page)
        self.assertIn('class="pnl-cards"', august_page)
        self.assertIn("nav-toggle", august_page)

        september_page = self.authed("GET", "/portal/pnl?month=2026-03")[2].decode()
        wages = september_page.split('id="pnl-portal-wages"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$286.72", wages)
        self.assertIn("Included in Xero", wages)
        self.assertNotIn('id="xero-pnl-empty"', september_page)
        opex = september_page.split('id="pnl-opex"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$296.72", opex)
        self.assertIn("$354.00", opex)

        october = self.authed("GET", "/portal/pnl?month=2026-10")[2].decode()
        self.assertIn("Purchases - Fuel", october)
        self.assertIn("$79,072.96", october)
        self.assertIn("Wages and Salaries", october)
        self.assertIn("$21,199.73", october)
        self.assertIn("Xero purchases are by bill date, not stock used.", october)
        rent = october.split('id="pnl-rent"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Rent (portal, $321.13/day inc GST)", rent)
        self.assertIn("$9,050.14", rent)
        self.assertIn("321.13 / 1.1", rent)
        self.assertIn("$291.94", rent)
        self.assertIn("1 Oct 2026 to 31 Oct 2026", rent)
        self.assertIn("31 days", rent)
        self.assertIn("Every day of the month is counted.", rent)
        self.assertIn("removed from Purchases - Fuel", rent)
        fuel_rent = october.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Less rent included in United fuel debits", fuel_rent)
        self.assertIn("-$9,050.14", fuel_rent)
        self.assertIn("already include this daily rent", fuel_rent)
        self.assertIn("total costs and net profit do not change", fuel_rent)
        cos = october.split('id="pnl-cos"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$124,296.71", cos)
        opex = october.split('id="pnl-opex"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("$37,301.77", opex)
        self.assertIn('id="rent-setting"', october)
        self.assertIn('value="321.13"', october)
        self.assertIn('value="2026-07-01"', october)
        still = self.authed("GET", "/portal/pnl")[2].decode()
        self.assertIn('id="xero-pnl-empty"', still)
        self.assertNotIn('id="pnl-rent"', still)
        self.assertIn("month to date", still.split('id="pnl-period"', 1)[1].split("</p>", 1)[0])

    def test_pnl_same_month_last_year(self):
        """November 2026 sits beside November 2025, and December beside December 2025.

        Missing last-year accounts stay blank. Change stays this month minus the previous month.
        """
        from datetime import date
        import portal_pnl
        self.login()

        def accounts(rows):
            return [
                {"section": section, "accountName": name, "accountId": account_id, "amount": amount}
                for section, name, account_id, amount in rows
            ]

        cost = "Less Cost of Sales"
        expense = "Less Operating Expenses"
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-10", "accounts": accounts([
            (cost, "Purchases - Fuel", "fuel", 100),
            (expense, "Wages and Salaries", "wages", 400),
            (expense, "Superannuation", "super", 40),
        ])})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-11", "accounts": accounts([
            (cost, "Purchases - Fuel", "fuel", 1000),
            (cost, "Purchases - Shop", "shop", 400),
            (expense, "Cleaning", "clean", 30),
            (expense, "Wages and Salaries", "wages", 500),
            (expense, "Superannuation", "super", 50),
        ])})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2025-11", "accounts": accounts([
            (cost, "Purchases - Shop", "shop-2025", 350),
            (expense, "Wages and Salaries", "wages", 480),
            (expense, "Superannuation", "super", 48),
            (expense, "Electricity", "elec", 20),
        ])})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-12", "accounts": accounts([
            (cost, "Purchases - Fuel", "fuel", 10),
            (expense, "Wages and Salaries", "wages", 100),
            (expense, "Superannuation", "super", 12),
        ])})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2025-12", "accounts": accounts([
            (cost, "Purchases - Shop", "shop-2025", 70),
            (expense, "Wages and Salaries", "wages", 90),
            (expense, "Superannuation", "super", 9),
            (expense, "Bank Fees", "bank", 15),
        ])})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-06", "accounts": accounts([
            (expense, "Cleaning", "clean", 5),
        ])})[0], 200)

        def nums(fragment):
            return re.findall(r'<td class="num">(.*?)</td>', fragment)

        def row_label(html, label):
            needle = f">{label}</td>"
            self.assertIn(needle, html, label)
            return html.split(needle, 1)[1].split("</tr>", 1)[0]

        c = server.db()
        try:
            november = portal_pnl.build(c, date(2026, 11, 1), date(2026, 11, 11))
            december = portal_pnl.build(c, date(2026, 12, 1), date(2026, 12, 18))
        finally:
            c.close()
        self.assertEqual(november["ly_month"], "2025-11")
        self.assertTrue(november["ly_loaded"])
        self.assertEqual(november["prev_month"], "2026-10")
        self.assertEqual(december["ly_month"], "2025-12")
        self.assertTrue(december["ly_loaded"])

        def line(statement, label):
            found = [row for row in statement["rows"] if row.get("label") == label]
            self.assertEqual(len(found), 1, label)
            return found[0]

        fuel = line(november, "Purchases - Fuel")
        self.assertEqual(fuel["this"], Decimal("1000.00"))
        self.assertIsNone(fuel["ly"])
        self.assertEqual(fuel["prev"], Decimal("100.00"))
        self.assertEqual(fuel["change"], Decimal("900.00"))
        shop = line(november, "Purchases - Shop")
        self.assertEqual(shop["this"], Decimal("400.00"))
        self.assertEqual(shop["ly"], Decimal("350.00"))
        self.assertEqual(shop["prev"], Decimal("0.00"))
        wages = line(november, "Wages and Salaries")
        self.assertEqual(wages["this"], Decimal("500.00"))
        self.assertEqual(wages["ly"], Decimal("480.00"))
        self.assertEqual(wages["prev"], Decimal("400.00"))
        self.assertEqual(wages["change"], Decimal("100.00"))
        superannuation = line(november, "Superannuation")
        self.assertEqual(superannuation["ly"], Decimal("48.00"))
        self.assertEqual(superannuation["change"], Decimal("10.00"))
        electricity = line(november, "Electricity")
        self.assertIsNone(electricity["this"])
        self.assertIsNone(electricity["prev"])
        self.assertEqual(electricity["ly"], Decimal("20.00"))
        self.assertIsNone(electricity["change"])
        cleaning = line(november, "Cleaning")
        self.assertEqual(cleaning["this"], Decimal("30.00"))
        self.assertIsNone(cleaning["ly"])
        wage_cost = line(november, "Total wage cost")
        self.assertEqual(wage_cost["id"], "pnl-wage-cost")
        self.assertEqual(wage_cost["this"], Decimal("550.00"))
        self.assertEqual(wage_cost["ly"], Decimal("528.00"))
        self.assertEqual(wage_cost["prev"], Decimal("440.00"))
        self.assertEqual(wage_cost["change"], Decimal("110.00"))

        dec_wages = line(december, "Wages and Salaries")
        self.assertEqual(dec_wages["this"], Decimal("100.00"))
        self.assertEqual(dec_wages["ly"], Decimal("90.00"))
        self.assertEqual(dec_wages["prev"], Decimal("500.00"))
        self.assertEqual(dec_wages["change"], Decimal("-400.00"))
        dec_fuel = line(december, "Purchases - Fuel")
        self.assertIsNone(dec_fuel["ly"])
        self.assertEqual(dec_fuel["prev"], Decimal("1000.00"))
        dec_shop = line(december, "Purchases - Shop")
        self.assertEqual(dec_shop["ly"], Decimal("70.00"))
        self.assertEqual(line(december, "Total wage cost")["ly"], Decimal("99.00"))
        self.assertEqual(line(december, "Total wage cost")["this"], Decimal("112.00"))
        self.assertEqual(line(december, "Bank Fees")["ly"], Decimal("15.00"))
        self.assertIsNone(line(december, "Bank Fees")["this"])
        self.assertFalse(any(row.get("label") == "Electricity" for row in december["rows"]))
        self.assertFalse(any(row.get("label") == "Bank Fees" for row in november["rows"]))

        page = self.authed("GET", "/portal/pnl?month=2026-11")[2].decode()
        period = page.split('id="pnl-period"', 1)[1].split("</p>", 1)[0]
        self.assertIn("November 2025 is the same month last year", period)
        self.assertIn("October 2026", period)
        head = page.split("<thead>", 1)[1].split("</thead>", 1)[0]
        self.assertLess(head.index("November 2026"), head.index("November 2025"))
        self.assertLess(head.index("November 2025"), head.index("October 2026"))
        self.assertLess(head.index("October 2026"), head.index(">Change<"))
        fuel_cells = nums(row_label(page, "Purchases - Fuel"))
        self.assertEqual(fuel_cells, ["$1,000.00", "—", "$100.00", "$900.00"])
        self.assertNotIn("$0.00", fuel_cells)
        shop_cells = nums(row_label(page, "Purchases - Shop"))
        self.assertEqual(shop_cells[1], "$350.00")
        self.assertNotEqual(shop_cells[1], "$0.00")
        wage_cells = nums(row_label(page, "Wages and Salaries"))
        self.assertEqual(wage_cells, ["$500.00", "$480.00", "$400.00", "$100.00"])
        super_cells = nums(row_label(page, "Superannuation"))
        self.assertEqual(super_cells, ["$50.00", "$48.00", "$40.00", "$10.00"])
        total_cells = nums(page.split('id="pnl-wage-cost"', 1)[1].split("</tr>", 1)[0])
        self.assertEqual(total_cells, ["$550.00", "$528.00", "$440.00", "$110.00"])
        power_cells = nums(row_label(page, "Electricity"))
        self.assertEqual(power_cells, ["—", "$20.00", "—", "—"])
        self.assertNotIn("$0.00", power_cells)
        clean_cells = nums(row_label(page, "Cleaning"))
        self.assertEqual(clean_cells[1], "—")
        rent_cells = nums(page.split('id="pnl-rent">', 1)[1].split("</tr>", 1)[0])
        self.assertEqual(rent_cells[1], "—")
        self.assertNotEqual(rent_cells[1], "$0.00")
        self.assertIn("November 2025", page.split('class="pnl-cards"', 1)[1])
        self.assertNotIn("Bank Fees", page.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0])

        missing = self.authed("GET", "/portal/pnl?month=2026-06")[2].decode()
        ly_missing = missing.split('id="pnl-ly-missing"', 1)[1].split("</p>", 1)[0]
        self.assertIn("June 2025: Xero P&L not loaded yet", ly_missing)
        self.assertIn('id="pnl-prev-missing"', missing)
        june_clean = nums(row_label(missing, "Cleaning"))
        self.assertEqual(june_clean, ["$5.00", "—", "—", "—"])

        old_now = server.now
        server.now = lambda: datetime(2026, 12, 18, 15, 0, tzinfo=server.TZ)
        try:
            self.login()
            status, _, raw, _ = self.authed("GET", "/portal/pnl?month=2026-12")
            december_page = raw.decode()
        finally:
            server.now = old_now
        self.assertEqual(status, 200, december_page[:500])
        dec_head = december_page.split("<thead>", 1)[1].split("</thead>", 1)[0]
        self.assertLess(dec_head.index("December 2026"), dec_head.index("December 2025"))
        self.assertLess(dec_head.index("December 2025"), dec_head.index("November 2026"))
        dec_wage_cells = nums(row_label(december_page, "Wages and Salaries"))
        self.assertEqual(dec_wage_cells, ["$100.00", "$90.00", "$500.00", "-$400.00"])
        dec_fuel_cells = nums(row_label(december_page, "Purchases - Fuel"))
        self.assertEqual(dec_fuel_cells[1], "—")
        self.assertNotIn("$0.00", dec_fuel_cells)
        dec_total = nums(december_page.split('id="pnl-wage-cost"', 1)[1].split("</tr>", 1)[0])
        self.assertEqual(dec_total, ["$112.00", "$99.00", "$550.00", "-$438.00"])
        statement = december_page.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0]
        self.assertIn("Bank Fees", statement)
        self.assertNotIn("Electricity", statement)
        self.assertNotIn("$480.00", statement)

    def test_portal_daily_rent(self):
        """Portal rent is ex GST, and the same amount is removed from Purchases - Fuel."""
        from datetime import date
        from decimal import Decimal
        import portal_pnl
        self.login()
        daily = portal_pnl.daily_ex_gst(Decimal("321.13"))
        self.assertEqual(daily, Decimal("291.94"))
        october_rent = daily * 31
        november_rent = daily * 11
        self.assertEqual(october_rent, Decimal("9050.14"))
        self.assertEqual(november_rent, Decimal("3211.34"))

        def accounts(fuel, cleaning, extra=None):
            rows = [
                {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel", "amount": fuel},
                {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean", "amount": cleaning},
            ]
            if extra:
                rows.append(extra)
            return rows

        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-02", "accounts": accounts(800, 50)})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-10", "accounts": accounts(1000, 40)})[0], 200)
        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-11", "accounts": accounts(500, 20)})[0], 200)

        c = server.db()
        try:
            february = portal_pnl.build(c, date(2026, 2, 1), date(2026, 11, 11))
            october = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
            november = portal_pnl.build(c, date(2026, 11, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(february["rent"], Decimal("0.00"))
        self.assertEqual(february["cost"], Decimal("800.00"))
        self.assertEqual(february["expenses"], Decimal("50.00"))
        self.assertFalse(october["mtd"])
        self.assertEqual(october["rent"], october_rent)
        self.assertEqual(october["rent_days"], 31)
        self.assertEqual(october["cost"], Decimal("1000.00") - october_rent)
        self.assertEqual(october["expenses"], Decimal("40.00") + october_rent)
        self.assertEqual(october["cost"] + october["expenses"], Decimal("1040.00"))
        self.assertTrue(november["mtd"])
        self.assertEqual(november["end"], date(2026, 11, 11))
        self.assertEqual(november["rent"], november_rent)
        self.assertEqual(november["rent_days"], 11)
        self.assertEqual(november["prev_rent"], october_rent)
        self.assertEqual(november["cost"], Decimal("500.00") - november_rent)
        self.assertEqual(november["expenses"], Decimal("20.00") + november_rent)
        self.assertEqual(november["cost"] + november["expenses"], Decimal("520.00"))
        self.assertEqual(november["prev_expenses"], Decimal("40.00") + october_rent)

        page = self.authed("GET", "/portal/pnl?month=2026-11")[2].decode()
        self.assertIn("through 11 Nov 2026", page)
        rent = page.split('id="pnl-rent"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Rent (portal, $321.13/day inc GST)", rent)
        self.assertIn("$3,211.34", rent)
        self.assertIn("$9,050.14", rent)
        self.assertIn("1 Nov 2026 to 11 Nov 2026", rent)
        self.assertIn("11 days", rent)
        self.assertIn("same month-to-date date this page uses for sales", rent)
        self.assertIn("1 Oct 2026 to 31 Oct 2026", rent)
        fuel = page.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Less rent included in United fuel debits", fuel)
        self.assertIn("-$3,211.34", fuel)
        self.assertIn("-$9,050.14", fuel)
        self.assertIn("United Petroleum direct debits", fuel)
        self.assertIn('title="', rent)

        skipped = self.ingest("xero-pnl", {"month": "2026-10", "accounts": accounts(1000, 40, {
            "section": "Less Operating Expenses", "accountName": "Rent & Lease", "accountId": "xero-rent", "amount": 5000,
        })})
        self.assertEqual(skipped[0], 200)
        c = server.db()
        try:
            held = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertTrue(held["rent_skipped"])
        self.assertEqual(held["rent"], Decimal("0.00"))
        self.assertEqual(held["cost"], Decimal("1000.00"))
        self.assertEqual(held["expenses"], Decimal("5040.00"))
        held_page = self.authed("GET", "/portal/pnl?month=2026-10")[2].decode()
        self.assertIn("Rent &amp; Lease", held_page)
        self.assertIn("$1,000.00", held_page)
        self.assertNotIn('id="pnl-rent"', held_page)
        self.assertNotIn("-$9,050.14", held_page)
        warning = held_page.split('id="pnl-rent-xero"', 1)[1].split("</div>", 1)[0]
        self.assertIn("portal daily rent line is not added", warning)
        self.assertIn("Purchases - Fuel is left as Xero recorded it", warning)
        self.assertIn("Rent &amp; Lease", warning)
        compared = self.authed("GET", "/portal/pnl?month=2026-11")[2].decode()
        rent_row = compared.split('id="pnl-rent"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("In Xero", rent_row)
        self.assertIn("$3,211.34", rent_row)
        self.assertNotIn("$9,050.14", rent_row)
        fuel_row = compared.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Left in fuel", fuel_row)
        self.assertIn("-$3,211.34", fuel_row)
        self.assertNotIn("-$9,050.14", fuel_row)

        rental = self.ingest("xero-pnl", {"month": "2026-10", "accounts": accounts(1000, 40, {
            "section": "Less Operating Expenses", "accountName": "Equipment Rental", "accountId": "rental", "amount": 15,
        })})
        self.assertEqual(rental[0], 200)
        c = server.db()
        try:
            restored = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertFalse(restored["rent_skipped"])
        self.assertEqual(restored["rent"], october_rent)
        self.assertEqual(restored["cost"], Decimal("1000.00") - october_rent)
        self.assertEqual(restored["expenses"], Decimal("55.00") + october_rent)

        token = self.csrf_from(self.authed("GET", "/portal/pnl?month=2026-10")[2].decode())
        bad = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": token, "action": "save_rent_rate", "month": "2026-10",
            "daily_inc": "nope", "effective_from": "2026-11-01",
        }))
        self.assertEqual(bad[0], 400)
        self.assertIn("daily rent including GST", bad[2].decode())
        saved = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": token, "action": "save_rent_rate", "month": "2026-10",
            "daily_inc": "220.00", "effective_from": "2026-11-01",
        }))
        self.assertEqual(saved[0], 302)
        self.assertIn("month=2026-10", saved[1].get("Location", ""))
        self.assertIn("ok=rent", saved[1].get("Location", ""))
        changed = self.authed("GET", saved[1]["Location"])[2].decode()
        self.assertIn("Saved. The rent rate is stored on this portal only.", changed)
        self.assertIn("$220.00 from 1 Nov 2026", changed)
        c = server.db()
        try:
            october_after = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
            november_after = portal_pnl.build(c, date(2026, 11, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(october_after["rent"], october_rent)
        self.assertEqual(october_after["cost"] + october_after["expenses"], Decimal("1000.00") + Decimal("55.00"))
        self.assertEqual(november_after["rent"], Decimal("200.00") * 11)
        self.assertEqual(november_after["cost"] + november_after["expenses"], Decimal("520.00"))
        november_page = self.authed("GET", "/portal/pnl?month=2026-11")[2].decode()
        november_label = november_page.split('id="pnl-rent"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Rent (portal, $220.00/day inc GST)", november_label)
        self.assertIn("$2,200.00", november_label)
        self.assertIn("-$2,200.00", november_page.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0])

        token = self.csrf_from(november_page)
        mixed = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": token, "action": "save_rent_rate", "month": "2026-10",
            "daily_inc": "440.00", "effective_from": "2026-10-16",
        }))
        self.assertEqual(mixed[0], 302)
        c = server.db()
        try:
            split = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
        finally:
            c.close()
        split_rent = (Decimal("291.94") * 15) + (Decimal("400.00") * 16)
        self.assertEqual(split_rent, Decimal("10779.10"))
        self.assertEqual(split["rent"], split_rent)
        self.assertEqual(split["rent_days"], 31)
        self.assertEqual(split["cost"] + split["expenses"], Decimal("1055.00"))
        split_page = self.authed("GET", "/portal/pnl?month=2026-10")[2].decode()
        split_row = split_page.split('id="pnl-rent"', 1)[1].split("</tr>", 1)[0]
        self.assertIn(">Rent (portal)<", split_row)
        self.assertIn("1 Oct 2026 to 15 Oct 2026", split_row)
        self.assertIn("16 Oct 2026 to 31 Oct 2026", split_row)
        self.assertIn("440.00 / 1.1", split_row)
        self.assertIn("-$10,779.10", split_page.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0])

    def test_manual_pnl_adjustments(self):
        """Portal-only P&L lines, including the October 2026 United fuel seed."""
        import csv
        from datetime import date
        from decimal import Decimal, ROUND_HALF_UP
        import portal_pnl
        self.login()
        advice_path = ROOT / "tools" / "fixtures" / "oct-2026-united-advices.csv"
        with advice_path.open(encoding="utf-8") as advice_file:
            advice_rows = list(csv.DictReader(advice_file))
        advice_inc = sum((Decimal(row["amount_inc"]) for row in advice_rows), Decimal("0"))
        advice_ex = (advice_inc / Decimal("1.1")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.assertEqual(len(advice_rows), 20)
        self.assertEqual(advice_inc, Decimal("193539.02"))
        self.assertEqual(advice_ex, Decimal("175944.56"))
        self.assertEqual(portal_pnl.FUEL_SEED_AMOUNT, advice_ex)
        fifteenth = next(row for row in advice_rows if row["day_sheet_date"] == "2026-10-15")
        self.assertEqual(fifteenth["amount_inc"], "9459.91")
        self.assertEqual(fifteenth["doc"], "DS000560243")
        days = sorted(row["day_sheet_date"] for row in advice_rows)
        self.assertEqual(days[0], "2026-10-01")
        self.assertEqual(days[-1], "2026-10-20")
        self.assertEqual(len(set(days)), 20)

        sales = load("sales.json")
        october_sales = next(period["daily"] for period in sales["periods"] if period.get("id") == "lastmonth")
        october_online = [day for day in load("online-orders.json")["daily"] if str(day["date"]).startswith("2026-10")]
        self.assertEqual(len(october_sales), 31)
        c = server.db()
        try:
            saved_sales = portal.rows(c.execute(
                "SELECT * FROM portal_sales_days WHERE date>='2026-10-01' AND date<='2026-10-31'"
            ))
            saved_online = portal.rows(c.execute(
                "SELECT * FROM portal_online_days WHERE date>='2026-10-01' AND date<='2026-10-31'"
            ))
            saved_meta = portal.one(c.execute("SELECT v FROM portal_meta WHERE k='online-orders'"))
        finally:
            c.close()

        def _restore_october():
            c = server.db()
            try:
                c.execute("DELETE FROM portal_sales_days WHERE date>='2026-10-01' AND date<='2026-10-31'")
                c.execute("DELETE FROM portal_online_days WHERE date>='2026-10-01' AND date<='2026-10-31'")
                for row in saved_sales:
                    c.execute(
                        """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (row["date"], row["total"], row["shop"], row["fuel"], row["gp"], row["gp_pct"], row["coverage"],
                         row["missing"], row["products"], row["covered_ex"], row["source_as_of"]),
                    )
                for row in saved_online:
                    c.execute(
                        """INSERT INTO portal_online_days(date,orders,total,fees,refunds,net,source_as_of)
                           VALUES(?,?,?,?,?,?,?)""",
                        (row["date"], row["orders"], row["total"], row["fees"], row["refunds"], row["net"], row["source_as_of"]),
                    )
                if saved_meta:
                    c.execute(
                        "INSERT INTO portal_meta(k,v) VALUES('online-orders',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (saved_meta["v"],),
                    )
                else:
                    c.execute("DELETE FROM portal_meta WHERE k='online-orders'")
                c.commit()
            finally:
                c.close()

        self.addCleanup(_restore_october)
        c = server.db()
        try:
            c.execute("DELETE FROM portal_sales_days WHERE date>='2026-10-01' AND date<='2026-10-31'")
            c.execute("DELETE FROM portal_online_days WHERE date>='2026-10-01' AND date<='2026-10-31'")
            for day in october_sales:
                c.execute(
                    """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (day["date"], day["total"], day["shop"], day["fuel"], day.get("gp") or 0, day.get("gpPct") or 0,
                     day.get("coverage") or 0, day.get("missing") or 0, day.get("products") or 0,
                     day.get("coveredEx") or 0, "2026-10-31"),
                )
            for day in october_online:
                c.execute(
                    """INSERT INTO portal_online_days(date,orders,total,fees,refunds,net,source_as_of)
                       VALUES(?,?,?,?,?,?,?)""",
                    (day["date"], day["orders"], day["total"], day["fees"], day["refunds"], day["net"], "2026-10-31"),
                )
            portal.meta_set(c, "online-orders", {"asOf": "2026-10-31", "source": "test"})
            c.commit()
        finally:
            c.close()

        sys.path.insert(0, str(ROOT / "tools"))
        import xero_pnl
        sample = xero_pnl.ingest_data((ROOT / "tools" / "fixtures" / "xero-pnl-oct-2026-sample.txt").read_text(), "2026-10")
        self.assertEqual(self.ingest("xero-pnl", sample)[0], 200)
        c = server.db()
        try:
            before = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
            self.assertEqual(portal_pnl.seed(c), 1)
            self.assertEqual(portal_pnl.seed(c), 0)
            c.commit()
            after = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
            stored = portal.rows(c.execute("SELECT * FROM portal_pnl_adjustments WHERE month='2026-10'"))
        finally:
            c.close()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["label"], portal_pnl.FUEL_SEED_LABEL)
        self.assertEqual(stored[0]["section"], "cost")
        self.assertEqual(stored[0]["account_name"], "Purchases - Fuel")
        self.assertEqual(stored[0]["note"], portal_pnl.FUEL_SEED_NOTE)
        self.assertEqual(portal._cents(stored[0]["amount"]), Decimal("175944.56"))
        seeded_id = stored[0]["id"]
        self.assertEqual(before["income"], Decimal("464282.42"))
        self.assertEqual(before["cost"], Decimal("124296.71"))
        self.assertEqual(before["gross"], Decimal("339985.71"))
        self.assertEqual(before["expenses"], Decimal("37301.77"))
        self.assertEqual(before["rent"], Decimal("9050.14"))
        self.assertEqual(before["net"], Decimal("302683.94"))
        self.assertEqual(after["income"], before["income"])
        self.assertEqual(after["rent"], before["rent"])
        self.assertEqual(after["expenses"], before["expenses"])
        self.assertEqual(after["cost"], Decimal("300241.27"))
        self.assertEqual(after["gross"], Decimal("164041.15"))
        self.assertEqual(after["net"], Decimal("126739.38"))
        self.assertEqual(before["net"] - after["net"], Decimal("175944.56"))
        self.assertEqual(after["cost"] - before["cost"], Decimal("175944.56"))

        page = self.authed("GET", "/portal/pnl?month=2026-10")[2].decode()
        statement = page.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0]
        self.assertLess(statement.index("Purchases - Fuel"), statement.index(portal_pnl.FUEL_SEED_LABEL))
        self.assertLess(statement.index(portal_pnl.FUEL_SEED_LABEL), statement.index("Less rent included in United fuel debits"))
        fuel_row = statement.split("Purchases - Fuel", 1)[1].split("</tr>", 1)[0]
        self.assertIn("$79,072.96", fuel_row)
        self.assertNotIn("175,944.56", fuel_row)
        manual = statement.split(portal_pnl.FUEL_SEED_LABEL, 1)[1].split("</tr>", 1)[0]
        self.assertIn("$175,944.56", manual)
        self.assertIn("Manual portal adjustment, not from Xero.", manual)
        self.assertIn("CSJR765", manual)
        self.assertIn("193,539.02", manual)
        self.assertIn("627", manual)
        self.assertIn('class="pnl-manual"', statement)
        self.assertIn("-$9,050.14", statement.split('id="pnl-rent-fuel"', 1)[1].split("</tr>", 1)[0])
        self.assertIn("$300,241.27", statement.split('id="pnl-cos"', 1)[1].split("</tr>", 1)[0])
        self.assertIn("$164,041.15", statement.split('id="pnl-gross-row"', 1)[1].split("</tr>", 1)[0])
        self.assertIn("$126,739.38", statement.split('id="pnl-net-row"', 1)[1].split("</tr>", 1)[0])
        self.assertIn("$37,301.77", statement.split('id="pnl-opex"', 1)[1].split("</tr>", 1)[0])
        editor = page.split('id="pnl-adjustments"', 1)[1]
        self.assertIn("Manual portal adjustment, not from Xero.", editor)
        self.assertIn("175944.56", editor)
        self.assertIn(portal_pnl.FUEL_SEED_NOTE, editor)
        self.assertIn("not in Xero", editor)
        self.assertIn('id="pnl-adj-delete-%s"' % seeded_id, editor)

        self.assertEqual(self.ingest("xero-pnl", sample)[0], 200)
        c = server.db()
        try:
            kept = portal.rows(c.execute("SELECT amount, seed_key FROM portal_pnl_adjustments WHERE month='2026-10'"))
            held = portal_pnl.build(c, date(2026, 10, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(len(kept), 1)
        self.assertEqual(portal._cents(kept[0]["amount"]), Decimal("175944.56"))
        self.assertEqual(held["net"], Decimal("126739.38"))

        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-11", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel-nov", "amount": 10},
        ]})[0], 200)
        c = server.db()
        try:
            november = portal_pnl.build(c, date(2026, 11, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(november["prev_net"], after["net"])
        self.assertEqual(november["prev_net"], Decimal("126739.38"))
        compared = self.authed("GET", "/portal/pnl?month=2026-11")[2].decode()
        compared_statement = compared.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0]
        compared_row = compared_statement.split(portal_pnl.FUEL_SEED_LABEL, 1)[1].split("</tr>", 1)[0]
        self.assertIn("$0.00", compared_row)
        self.assertIn("$175,944.56", compared_row)
        self.assertIn("Manual portal adjustment, not from Xero.", compared_row)
        self.assertIn("$300,241.27", compared_statement.split('id="pnl-cos"', 1)[1].split("</tr>", 1)[0])

        token = self.csrf_from(page)
        edited = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": token, "action": "save_pnl_adjustment", "month": "2026-10", "id": str(seeded_id),
            "label": portal_pnl.FUEL_SEED_LABEL, "section": "cost", "account_name": "Purchases - Fuel",
            "amount": "1.00", "note": portal_pnl.FUEL_SEED_NOTE,
        }))
        self.assertEqual(edited[0], 302)
        self.assertIn("ok=adjustment", edited[1].get("Location", ""))
        c = server.db()
        try:
            self.assertEqual(portal_pnl.seed(c), 0)
            c.commit()
            changed = portal.one(c.execute("SELECT amount, seed_key FROM portal_pnl_adjustments WHERE id=?", (seeded_id,)))
        finally:
            c.close()
        self.assertEqual(portal._cents(changed["amount"]), Decimal("1.00"))
        self.assertEqual(changed["seed_key"], portal_pnl.FUEL_SEED_KEY)
        saved_page = self.authed("GET", edited[1]["Location"])[2].decode()
        self.assertIn("This adjustment is stored on this portal only. Nothing was sent to Xero.", saved_page)

        removed = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(saved_page), "action": "delete_pnl_adjustment", "month": "2026-10", "id": str(seeded_id),
        }))
        self.assertEqual(removed[0], 302)
        self.assertIn("ok=adjustment-deleted", removed[1].get("Location", ""))
        c = server.db()
        try:
            self.assertEqual(portal_pnl.seed(c), 0)
            c.commit()
            gone = portal.one(c.execute("SELECT id FROM portal_pnl_adjustments WHERE month='2026-10'"))
        finally:
            c.close()
        self.assertIsNone(gone)
        deleted_page = self.authed("GET", removed[1]["Location"])[2].decode()
        self.assertIn("Deleted. Nothing was sent to Xero.", deleted_page)
        self.assertNotIn(portal_pnl.FUEL_SEED_LABEL, deleted_page.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0])

        self.assertEqual(self.ingest("xero-pnl", {"month": "2026-04", "accounts": [
            {"section": "Less Cost of Sales", "accountName": "Purchases - Fuel", "accountId": "fuel-apr", "amount": 100},
            {"section": "Less Operating Expenses", "accountName": "Cleaning", "accountId": "clean-apr", "amount": 20},
        ]})[0], 200)
        c = server.db()
        try:
            c.execute(
                """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                   VALUES('2026-04-02',110,110,0,0,0,1,0,1,0,'2026-04-02')"""
            )
            c.commit()
        finally:
            c.close()
        self.addCleanup(self._delete_april_sale)
        april_page = self.authed("GET", "/portal/pnl?month=2026-04")[2].decode()
        bad = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(april_page), "action": "save_pnl_adjustment", "month": "2026-04",
            "label": "Shop tidy", "section": "nope", "account_name": "", "amount": "5", "note": "",
        }))
        self.assertEqual(bad[0], 400)
        self.assertIn("Choose a section.", bad[2].decode())
        self.assertIn('id="pnl-adjustment-error"', bad[2].decode())
        bad_amount = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(bad[2].decode()), "action": "save_pnl_adjustment", "month": "2026-04",
            "label": "Shop tidy", "section": "expense", "account_name": "Cleaning", "amount": "nope", "note": "",
        }))
        self.assertEqual(bad_amount[0], 400)
        self.assertIn("amount ex GST", bad_amount[2].decode())
        added = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(bad_amount[2].decode()), "action": "save_pnl_adjustment", "month": "2026-04",
            "label": "<b>Shop tidy</b>", "section": "expense", "account_name": "Cleaning", "amount": "12.50", "note": "Portal only",
        }))
        self.assertEqual(added[0], 302)
        tidy = self.authed("GET", added[1]["Location"])[2].decode()
        self.assertIn("&lt;b&gt;Shop tidy&lt;/b&gt;", tidy)
        self.assertNotIn("<b>Shop tidy</b>", tidy)
        c = server.db()
        try:
            april = portal_pnl.build(c, date(2026, 4, 1), date(2026, 11, 11))
            tidy_row = portal.one(c.execute("SELECT id FROM portal_pnl_adjustments WHERE month='2026-04'"))
        finally:
            c.close()
        self.assertEqual(april["cost"], Decimal("100.00"))
        self.assertEqual(april["expenses"], Decimal("32.50"))
        self.assertEqual(april["income"], Decimal("100.00"))
        self.assertEqual(april["net"], Decimal("-32.50"))
        self.assertLess(
            tidy.split('id="pnl-statement"', 1)[1].index("Cleaning"),
            tidy.split('id="pnl-statement"', 1)[1].index("Shop tidy"),
        )
        fuel_added = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(tidy), "action": "save_pnl_adjustment", "month": "2026-04",
            "label": "Extra fuel", "section": "cost", "account_name": "Purchases - Fuel", "amount": "40", "note": "",
        }))
        self.assertEqual(fuel_added[0], 302)
        c = server.db()
        try:
            with_fuel = portal_pnl.build(c, date(2026, 4, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(with_fuel["cost"], Decimal("140.00"))
        self.assertEqual(with_fuel["expenses"], Decimal("32.50"))
        self.assertEqual(with_fuel["net"], Decimal("-72.50"))
        fuel_page = self.authed("GET", "/portal/pnl?month=2026-04")[2].decode()
        fuel_statement = fuel_page.split('id="pnl-statement"', 1)[1].split('id="pnl-note"', 1)[0]
        self.assertLess(fuel_statement.index("Purchases - Fuel"), fuel_statement.index("Extra fuel"))
        self.assertNotIn('id="pnl-rent-fuel"', fuel_statement)
        updated = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(fuel_page), "action": "save_pnl_adjustment", "month": "2026-04", "id": str(tidy_row["id"]),
            "label": "Shop tidy", "section": "expense", "account_name": "Cleaning", "amount": "10", "note": "",
        }))
        self.assertEqual(updated[0], 302)
        c = server.db()
        try:
            edited_april = portal_pnl.build(c, date(2026, 4, 1), date(2026, 11, 11))
        finally:
            c.close()
        self.assertEqual(edited_april["expenses"], Decimal("30.00"))
        self.assertEqual(edited_april["net"], Decimal("-70.00"))
        gone_april = self.authed("POST", "/portal/pnl", urlencode({
            "csrf": self.csrf_from(self.authed("GET", "/portal/pnl?month=2026-04")[2].decode()),
            "action": "delete_pnl_adjustment", "month": "2026-04", "id": str(tidy_row["id"]),
        }))
        self.assertEqual(gone_april[0], 302)
        c = server.db()
        try:
            after_delete = portal_pnl.build(c, date(2026, 4, 1), date(2026, 11, 11))
            left = portal.rows(c.execute("SELECT label FROM portal_pnl_adjustments WHERE month='2026-04'"))
        finally:
            c.close()
        self.assertEqual([row["label"] for row in left], ["Extra fuel"])
        self.assertEqual(after_delete["cost"], Decimal("140.00"))
        self.assertEqual(after_delete["expenses"], Decimal("20.00"))
        self.assertEqual(after_delete["net"], Decimal("-60.00"))

    def _delete_april_sale(self):
        c = server.db()
        try:
            c.execute("DELETE FROM portal_sales_days WHERE date='2026-04-02'")
            c.commit()
        finally:
            c.close()

    def _clear_hospo(self):
        c = server.db()
        try:
            c.execute("DELETE FROM portal_recipe_lines")
            c.execute("DELETE FROM portal_recipes")
            c.execute("DELETE FROM portal_targets")
            c.execute("DELETE FROM portal_area_roster")
            c.execute("DELETE FROM portal_sales_days WHERE date BETWEEN '2026-03-01' AND '2026-03-20'")
            c.execute("DELETE FROM portal_commission_days WHERE date BETWEEN '2026-03-01' AND '2026-03-20'")
            c.execute("DELETE FROM portal_bills WHERE bill_date BETWEEN '2026-03-01' AND '2026-03-20'")
            c.commit()
        finally:
            c.close()

    def test_owner_board_home_and_fonts(self):
        self._clear_hospo()
        self.login()
        page = self.authed("GET", "/portal")[2].decode()
        self.assertIn('id="home-board"', page)
        self.assertIn('href="/portal/week"', page)
        self.assertIn("Menu costing", page)
        status, headers, body, _ = self.request("GET", "/portal/recipes", headers={"X-Staff-Pin": "9999"})
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/portal/login")
        self.assertNotIn(b"Dish cost", body)
        status, headers, body, _ = self.request("GET", "/static/outfit-400.woff2")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "font/woff2")
        self.assertTrue(body.startswith(b"wOF2"))
        css = self.request("GET", "/static/portal.css")[2]
        self.assertIn(b"Fraunces", css)

    def test_weekly_result_separates_commission_shop_and_kitchen(self):
        self._clear_hospo()
        self.login()
        c = server.db()
        try:
            c.execute(
                """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                   VALUES('2026-03-02',1000,400,600,150,0.5,1,0,1,300,'2026-03-02')"""
            )
            c.execute(
                """INSERT INTO portal_commission_days(date,amount,status,ulp_l,diesel_l,pulp_l,litres,sales_inc,source_as_of)
                   VALUES('2026-03-02',80,'Reported',100,900,0,1000,600,'2026-03-02')"""
            )
            meta = portal.meta_get(c, "sales")
            kitchen = meta.get("kitchen") if isinstance(meta.get("kitchen"), dict) else {}
            days = [row for row in (kitchen.get("days") or []) if not (isinstance(row, list) and row and row[0] == "2026-03-02")]
            days.append(["2026-03-02", 110])
            kitchen["days"] = days
            meta["kitchen"] = kitchen
            portal.meta_set(c, "sales", meta)
            c.execute(
                """INSERT INTO portal_bills(bill_key,supplier,invoice_no,bill_date,ex_gst,inc_gst,status,source_as_of)
                   VALUES('bidfood-test','Bidfood','T1','2026-03-03',100,110,'A','2026-03-03'),
                          ('telstra-test','Telstra','T2','2026-03-04',20,22,'A','2026-03-04')"""
            )
            c.commit()
        finally:
            c.close()
        page = self.authed("GET", "/portal/week?week=2026-03-02")[2].decode()
        self.assertIn('id="week-pnl"', page)
        self.assertIn('id="pnl-fuel"', page)
        self.assertIn('id="pnl-kitchen"', page)
        self.assertIn("$80.00", page)
        self.assertIn("Pump fuel sales were $600.00", page)
        c = server.db()
        try:
            statement = portal_hospo.week_statement(c, date(2026, 3, 2))
        finally:
            c.close()
        self.assertEqual(statement["fuel_comm"], Decimal("80.00"))
        self.assertEqual(statement["kitchen_inc"], Decimal("110"))
        self.assertEqual(statement["cogs"], Decimal("100.00"))
        self.assertEqual(statement["other_bills"], Decimal("20.00"))

    def test_targets_save_and_remove(self):
        self._clear_hospo()
        self.login()
        page = self.authed("GET", "/portal/targets")[2].decode()
        form = (
            f"csrf={self.csrf_from(page)}&action=save&effective_from=2026-03-01"
            "&week_shop_sales=5000&week_wage_pct=25"
        )
        status, headers, _, _ = self.authed("POST", "/portal/targets", form)
        self.assertEqual(status, 302)
        self.assertTrue(headers.get("Location", "").startswith("/portal/targets"))
        saved = self.authed("GET", headers["Location"])[2].decode()
        self.assertIn("Targets saved", saved)
        self.assertIn("5000", saved.replace(",", ""))
        c = server.db()
        try:
            amount = portal.one(c.execute(
                "SELECT amount FROM portal_targets WHERE scope='week' AND metric='shop_sales'"
            ))["amount"]
        finally:
            c.close()
        self.assertEqual(amount, 5000)
        clear = self.authed("GET", "/portal/targets")[2].decode()
        status, _, _, _ = self.authed(
            "POST", "/portal/targets",
            f"csrf={self.csrf_from(clear)}&action=clear&scope=week&metric=shop_sales&effective_from=2026-03-01",
        )
        self.assertEqual(status, 302)
        c = server.db()
        try:
            left = portal.one(c.execute(
                "SELECT amount FROM portal_targets WHERE scope='week' AND metric='shop_sales'"
            ))
        finally:
            c.close()
        self.assertIsNone(left)

    def test_recipe_rounds_the_menu_price_up(self):
        self._clear_hospo()
        self.login()
        page = self.authed("GET", "/portal/recipes?new=1")[2].decode()
        fields = urlencode({
            "csrf": self.csrf_from(page),
            "action": "save_recipe",
            "name": "Bacon and egg muffin",
            "sell_inc": "6.50",
            "gst": "1",
            "target_gp": "45",
            "round_cents": "5",
            "ing_0": "Muffin",
            "qty_0": "1",
            "unit_0": "each",
            "cost_0": "1.03",
            "ing_1": "Egg",
            "qty_1": "1",
            "unit_1": "each",
            "cost_1": "0.40",
        })
        status, headers, body, _ = self.authed("POST", "/portal/recipes", fields)
        self.assertEqual(status, 302, body[:400])
        card = self.authed("GET", headers["Location"])[2].decode()
        self.assertIn('id="recipe-card"', card)
        self.assertIn("$1.43", card)
        price = portal_hospo.suggest_price(Decimal("1.43"), Decimal("0.45"), True, 5)
        self.assertIn(portal.money(price), card)
        self.assertGreaterEqual(portal_hospo.gp_ratio(price, Decimal("1.43"), True), Decimal("0.45"))

    def test_labour_roster_against_kitchen_hours(self):
        self._clear_hospo()
        self.login()
        page = self.authed("GET", "/portal/hours?week=2026-03-02")[2].decode()
        status, _, body, _ = self.authed("POST", "/portal/hours", urlencode({
            "csrf": self.csrf_from(page), "action": "add_staff", "week": "2026-03-02", "name": "Casey",
        }))
        self.assertEqual(status, 302, body[:300])
        c = server.db()
        try:
            person = portal.one(c.execute("SELECT id FROM portal_people WHERE name='Casey'"))
        finally:
            c.close()
        page = self.authed("GET", "/portal/hours?week=2026-03-02")[2].decode()
        status, _, body, _ = self.authed("POST", "/portal/hours", urlencode({
            "csrf": self.csrf_from(page), "action": "save_shift", "week": "2026-03-02",
            "person_id": person["id"], "work_date": "2026-03-02", "start_time": "06:00",
            "finish_time": "14:00", "break_minutes": "0", "area": "kitchen",
        }))
        self.assertEqual(status, 302, body[:300])
        labour = self.authed("GET", "/portal/labour?week=2026-03-02")[2].decode()
        status, _, body, _ = self.authed("POST", "/portal/labour", urlencode({
            "csrf": self.csrf_from(labour), "action": "save_roster", "week": "2026-03-02",
            "roster_kitchen_2026-03-02": "6", "roster_shop_2026-03-02": "4",
        }))
        self.assertEqual(status, 302, body[:300])
        shown = self.authed("GET", "/portal/labour?week=2026-03-02")[2].decode()
        self.assertIn('id="labour-kitchen"', shown)
        self.assertIn("Over", shown)
        c = server.db()
        try:
            row = portal.one(c.execute("SELECT hours, area FROM portal_roster WHERE work_date='2026-03-02'"))
            plan = portal.one(c.execute(
                "SELECT hours FROM portal_area_roster WHERE work_date='2026-03-02' AND area='kitchen'"
            ))
        finally:
            c.close()
        self.assertEqual(row["area"], "kitchen")
        self.assertEqual(row["hours"], 8)
        self.assertEqual(plan["hours"], 6)

    def test_cogs_marks_a_supplier_increase(self):
        self._clear_hospo()
        self.login()
        c = server.db()
        try:
            c.execute(
                """INSERT INTO portal_bills(bill_key,supplier,invoice_no,bill_date,ex_gst,inc_gst,status,source_as_of)
                   VALUES('cogs-a','Bidfood','A','2026-03-03',50,55,'A','2026-03-03'),
                          ('cogs-b','Bidfood','B','2026-03-10',200,220,'A','2026-03-10')"""
            )
            c.commit()
        finally:
            c.close()
        page = self.authed("GET", "/portal/cogs?week=2026-03-09")[2].decode()
        self.assertIn('id="cogs-suppliers"', page)
        self.assertIn("Bidfood", page)
        self.assertIn("Up", page)
        self.assertIn("$200.00", page)

    def test_what_if_doubles_fuel_commission_with_litres(self):
        self._clear_hospo()
        self.login()
        c = server.db()
        try:
            c.execute(
                """INSERT INTO portal_sales_days(date,total,shop,fuel,gp,gp_pct,coverage,missing,products,covered_ex,source_as_of)
                   VALUES('2026-03-02',1000,400,600,150,0.5,1,0,1,300,'2026-03-02')"""
            )
            c.execute(
                """INSERT INTO portal_commission_days(date,amount,status,litres,source_as_of)
                   VALUES('2026-03-02',80,'Reported',1000,'2026-03-02')"""
            )
            c.commit()
        finally:
            c.close()
        page = self.authed("GET", "/portal/explorer?week=2026-03-02&volume=100&price=100&hours=0&litres=2000")[2].decode()
        self.assertIn('id="explorer-net"', page)
        self.assertIn("$160.00", page)

    def tearDown(self):
        # The barcode-map test is the only one that writes this dataset. Clearing it here
        # keeps a failed assertion from leaking barcodes into later cases.
        c = server.db()
        try:
            codes = ("77001", "77003", "77004", "77005", "77006", "77008", "77099", "88001")
            marks = ",".join("?" for _ in codes)
            c.execute("DELETE FROM portal_blobs WHERE dataset='barcode-map'")
            c.execute("DELETE FROM portal_meta WHERE k='barcode-map'")
            c.execute(f"DELETE FROM portal_stock_counts WHERE code IN ({marks})", codes)
            c.execute(f"DELETE FROM portal_stock_audit WHERE code IN ({marks})", codes)
            c.execute(f"DELETE FROM portal_stock_items WHERE code IN ({marks})", codes)
            c.execute(
                "DELETE FROM portal_product_barcodes WHERE barcode IN ('9900000000082','012345000065','0012345000065','01234565')"
            )
            c.commit()
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
