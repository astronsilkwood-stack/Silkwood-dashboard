#!/usr/bin/env python3
"""Silkwood daily ops dashboard: stdlib HTTP server + SQLite. Run: python3 server.py (port 8787).

Public pickup orders (no staff PIN): GET /order, POST /api/order.
Owner portal (separate username and password): /portal. See README.
"""
import json, sqlite3, os, re, sys, threading, time, smtplib, ssl, html as H_
from decimal import Decimal, ROUND_HALF_UP
from email.message import EmailMessage
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import portal
import kitchen_shifts

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("SILKWOOD_DB", ROOT / "silkwood.db"))
TZ = ZoneInfo("Australia/Brisbane")
PORT = int(os.environ.get("PORT", "8787"))
# Public /order. Prices are recomputed from static/order/menu.json. Caps are per item.
ORDER_MAX_BODY = 65536
ORDER_RATE_MAX = 8
ORDER_RATE_WINDOW = 600
ORDER_QTY_CAP = {"takeaway": 30, "catering": 200}
ORDER_OPEN = 10 * 60 + 30       # 10:30 Australia/Brisbane
ORDER_CLOSE = 19 * 60 + 15      # 19:15
ORDER_LEAD = timedelta(minutes=20)
ORDER_DAYS = 7
ORDER_NAME_MAX = 80
ORDER_EMAIL_MAX = 120
ORDER_NOTE_MAX = 500
ORDER_ITEM_NOTE_MAX = 160
_order_hits = {}
_order_lock = threading.Lock()
_menu_cache = None
_menu_lock = threading.Lock()
COLD_STARTERS = ["Sandwiches", "Salad rolls", "Salad wraps", "Cheesecake", "Tiramisu", "Trifle", "Meals"]
# Old starter labels → the names staff should see. Custom foods that are not in this map are left alone.
COLD_RENAMES = {
    "salad sandwiches": "Sandwiches",
    "wraps": "Salad wraps",
    "salad rolls": "Salad rolls",
    "truffle": "Trifle",
}
# 8:30pm Australia/Brisbane. At or after this time the calendar day's final is sent if nobody submitted one.
AUTO_FINAL_AT = (20, 30)
RULES = {"fridge": ("max", 5), "freezer": ("max", -15), "hot": ("min", 60), "core": ("min", 75)}
TANKS = ["1 Unleaded", "2 P95", "3 Diesel", "4 Diesel", "5 Diesel"]
STARTERS = [  # kind, name, type, example(1=starter to confirm)
    ('fridge', 'Coca-Cola Drinks Fridge 1', 'fridge', 0),
    ('fridge', 'Coca-Cola Drinks Fridge 2', 'fridge', 0),
    ('fridge', 'Coca-Cola Drinks Fridge 3', 'fridge', 0),
    ('fridge', 'Parmalat Ice Break Fridge', 'fridge', 0),
    ('fridge', 'Dairy Farmers Fridge', 'fridge', 0),
    ('fridge', 'Monster Fridge', 'fridge', 0),
    ('fridge', 'Coca-Cola Mid-Size Fridge (Sandwiches)', 'fridge', 0),
    ('fridge', 'Trifle & Cheesecake Fridge', 'fridge', 0),
    ('freezer', 'Peters Ice Cream Freezer', 'freezer', 0),
    ('freezer', 'Stand-Up Freezer (Take-Home Ice Creams)', 'freezer', 0),
    ('kcheck', 'Kitchen Freezer 1', 'freezer', 0),
    ('kcheck', 'Kitchen Freezer 2', 'freezer', 0),
    ('kcheck', 'Kitchen Freezer 3', 'freezer', 0),
    ('kcheck', 'Walk-In Cool Room', 'fridge', 0),
    ('kcheck', 'Bain-marie', 'hot', 1),
    ('kcheck', 'Hot Box (Big)', 'hot', 0),
    ('kcheck', 'Hot Box (Crunchy Chicken)', 'hot', 0),
    ('kcheck', 'Cooked chicken core', 'core', 1),
    ('prep', 'Chips (portioned)', '', 1),
    ('prep', 'Salad mix', '', 1),
    ('prep', 'Crumbed chicken', '', 1),
    ('prep', 'Burger patties', '', 1),
    ('hotbox', 'Pies', '', 1),
    ('hotbox', 'Sausage rolls', '', 1),
    ('hotbox', 'Chicken tenders', '', 1),
    ('hotbox', 'Dim sims', '', 1),
    ('hotbox', 'Hash browns', '', 1),
]
STARTER_TASKS = [
    ("kitchen", "Wipe down benches and prep area", "daily", None), ("kitchen", "Turn on fryers and bain-marie", "daily", "06:00"),
    ("kitchen", "Clean fryer oil / filter", "weekly", None),
    ("shop", "Check and face up drinks fridges", "daily", None), ("shop", "Empty forecourt bins", "daily", "10:00"),
    ("shop", "Clean toilets", "daily", "14:00"),
]

def now():
    raw = os.environ.get("SILKWOOD_NOW", "").strip()
    if raw:
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            return dt.astimezone(TZ)
        except ValueError:
            pass
    return datetime.now(TZ)
def today(): return now().date().isoformat()
def _load_env():
    """Load .env.local then .env (Neon CLI writes these) without overriding real env vars."""
    for name in (".env.local", ".env"):
        f = Path(__file__).with_name(name)
        if not f.exists(): continue
        for line in f.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line: continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip(); v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)
_load_env()

def _ssl(url):
    if url and "sslmode=" not in url: url += ("&" if "?" in url else "?") + "sslmode=require"
    return url
DATABASE_URL = _ssl(os.environ.get("DATABASE_URL", "").strip())           # pooled (-pooler) for the app
DATABASE_URL_UNPOOLED = _ssl(os.environ.get("DATABASE_URL_UNPOOLED", "").strip()) or DATABASE_URL  # direct, for schema DDL
STAFF_PIN = os.environ.get("STAFF_PIN", "").strip()      # shared staff PIN; empty = no PIN (local use only)
MANAGER_PIN = os.environ.get("MANAGER_PIN") or os.environ.get("SILKWOOD_PIN") or "1945"
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

def _open_pg_pool():
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    # Neon's -pooler endpoint is PgBouncer (transaction mode): disable server-side prepared statements.
    # timeout is a few seconds so a saturated pool fails the request instead of holding it for 30s.
    # max_idle / max_lifetime recycle sockets before Neon drops them. check_connection discards one that is already dead.
    return ConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=True, timeout=5, max_idle=120, max_lifetime=600,
        kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10}, check=ConnectionPool.check_connection)

class PgConn:
    """Tiny adapter so the SQLite-style code also runs on Postgres (psycopg 3)."""
    _pool = None
    def __init__(self, direct=False):
        import psycopg
        from psycopg.rows import dict_row
        self.direct = direct
        self._returned = False
        if direct:   # schema/migrations over the direct (unpooled) endpoint, per Neon guidance
            self.c = psycopg.connect(DATABASE_URL_UNPOOLED, row_factory=dict_row); return
        if PgConn._pool is None:
            PgConn._pool = _open_pg_pool()
        self.c = PgConn._pool.getconn()
    def execute(self, sql, params=()):
        sql = sql.replace("INSERT OR REPLACE INTO task_done VALUES(?,?,?,?)",
              "INSERT INTO task_done VALUES(?,?,?,?) ON CONFLICT (task_id,date) DO UPDATE SET staff=EXCLUDED.staff, at=EXCLUDED.at")
        return self.c.execute(sql.replace("?", "%s"), params)
    def executescript(self, script):
        for st in script.split(";"):
            if st.strip(): self.c.execute(st.replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY"))
    def commit(self): self.c.commit()
    def close(self):
        """Return the connection. Idempotent, and it does not raise.

        Do not rollback before putconn. A socket Neon already dropped makes rollback() raise, and that
        used to skip putconn and leak the slot until the process was restarted. putconn rolls back a live
        transaction, or discards a dead socket and opens a replacement.
        """
        if self._returned: return
        self._returned = True
        conn = self.c
        if self.direct:
            try: conn.close()
            except Exception: pass
            return
        try:
            PgConn._pool.putconn(conn)
        except Exception as ex:
            print(f"db pool return failed: {type(ex).__name__}", flush=True)
            try: conn.close()
            except Exception: pass

def db():
    if PG: return PgConn()
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init():
    c = PgConn(direct=True) if PG else db()
    try:
        _init_schema(c)
    finally:
        c.close()
    portal.install()

def _init_schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, kind TEXT, name TEXT, type TEXT, example INTEGER DEFAULT 0, active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, tab TEXT, title TEXT, repeat TEXT, weekday INTEGER, due_time TEXT, start_date TEXT, active INTEGER DEFAULT 1, example INTEGER DEFAULT 0, created_by TEXT);
    CREATE TABLE IF NOT EXISTS task_done(task_id INT, date TEXT, staff TEXT, at TEXT, PRIMARY KEY(task_id,date));
    CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY, date TEXT, kind TEXT, ref TEXT, data TEXT, staff TEXT, at TEXT, bad INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS days(date TEXT PRIMARY KEY, staff TEXT, at TEXT, summary TEXT);
    CREATE TABLE IF NOT EXISTS shifts(id INTEGER PRIMARY KEY, date TEXT, staff TEXT, area TEXT, start_at TEXT, end_at TEXT, hours REAL);
    CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY, date TEXT, area TEXT, staff TEXT, at TEXT, snapshot TEXT, email_status TEXT, email_error TEXT, webhook_status TEXT);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, date TEXT, at TEXT, staff TEXT, action TEXT, detail TEXT);
    CREATE INDEX IF NOT EXISTS ix_task_done_date ON task_done(date);
    CREATE INDEX IF NOT EXISTS ix_logs_date ON logs(date);
    CREATE INDEX IF NOT EXISTS ix_shifts_date ON shifts(date);
    CREATE INDEX IF NOT EXISTS ix_submissions_date ON submissions(date);
    CREATE INDEX IF NOT EXISTS ix_audit_date ON audit(date);
    CREATE INDEX IF NOT EXISTS ix_tasks_active ON tasks(active, start_date);
    CREATE TABLE IF NOT EXISTS food_temps(id INTEGER PRIMARY KEY, date TEXT, food TEXT, stage TEXT, temp REAL, bad INTEGER DEFAULT 0, action TEXT, staff TEXT, at TEXT);
    CREATE TABLE IF NOT EXISTS hotbox_items(id INTEGER PRIMARY KEY, date TEXT, box TEXT, item TEXT, qty TEXT, time_in TEXT, out_at TEXT, out_by TEXT, outcome TEXT, staff TEXT, at TEXT);
    CREATE TABLE IF NOT EXISTS discards(id INTEGER PRIMARY KEY, date TEXT, item TEXT, qty TEXT, reason TEXT, hotbox_id INTEGER, staff TEXT, at TEXT);
    CREATE INDEX IF NOT EXISTS ix_food_temps_date ON food_temps(date);
    CREATE INDEX IF NOT EXISTS ix_hotbox_date ON hotbox_items(date);
    CREATE INDEX IF NOT EXISTS ix_hotbox_open ON hotbox_items(out_at);
    CREATE INDEX IF NOT EXISTS ix_discards_date ON discards(date);
    CREATE TABLE IF NOT EXISTS cold_items(id INTEGER PRIMARY KEY, date TEXT, item TEXT, qty TEXT, time_in TEXT, temp REAL, bad INTEGER DEFAULT 0, action TEXT, out_at TEXT, out_by TEXT, outcome TEXT, staff TEXT, at TEXT);
    CREATE INDEX IF NOT EXISTS ix_cold_items_date ON cold_items(date);
    CREATE INDEX IF NOT EXISTS ix_cold_items_open ON cold_items(out_at);
    CREATE TABLE IF NOT EXISTS closing_photos(id TEXT PRIMARY KEY, kind TEXT, mime TEXT, size INTEGER, data BYTEA, staff TEXT, at TEXT, submitted INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ix_closing_photos_at ON closing_photos(at);
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, created_at TEXT, payload TEXT, webhook_status TEXT, ip TEXT)
    """)
    c.commit()
    try:  # migrate older submissions tables
        c.execute("ALTER TABLE submissions ADD COLUMN webhook_status TEXT"); c.commit()
    except Exception:
        if PG: c.c.rollback()
    ensure_cold_items(c); c.commit()
    kitchen_shifts.ensure_schema(c); c.commit()
    if not c.execute("SELECT 1 FROM items WHERE kind<>'cold' LIMIT 1").fetchone():
        for i, (k, n, t, ex) in enumerate(STARTERS):
            c.execute("INSERT INTO items(kind,name,type,example,sort) VALUES(?,?,?,?,?)", (k, n, t, ex, i))
        for tab, title, rep, due in STARTER_TASKS:
            c.execute("INSERT INTO tasks(tab,title,repeat,weekday,due_time,start_date,example) VALUES(?,?,?,?,?,?,1)",
                      (tab, title, rep, 0 if rep == "weekly" else None, due, "2026-01-01"))
    c.commit()

def is_bad(typ, v):
    if typ not in RULES or v is None: return 0
    op, lim = RULES[typ]; return int(v > lim if op == "max" else v < lim)

def ensure_cold_items(c):
    """Cold holding always lists the standard foods. Renames the old starter labels; does not delete foods staff added."""
    canon = {n.lower(): n for n in COLD_STARTERS}

    def active():
        return [dict(r) for r in c.execute("SELECT id, name FROM items WHERE kind='cold' AND active=1 ORDER BY id")]

    def apply_name(target_for):
        for r in active():
            target = target_for(r["name"].strip())
            if not target or r["name"] == target: continue
            other = next((x for x in active() if x["name"].strip().lower() == target.lower() and x["id"] != r["id"]), None)
            if other: c.execute("UPDATE items SET active=0 WHERE id=?", (r["id"],))  # the standard name is already listed
            else: c.execute("UPDATE items SET name=? WHERE id=?", (target, r["id"]))

    apply_name(lambda n: COLD_RENAMES.get(n.lower()))
    apply_name(lambda n: canon.get(n.lower()))
    have = {r["name"].strip().lower() for r in active()}
    for i, n in enumerate(COLD_STARTERS):
        if n.lower() not in have:
            c.execute("INSERT INTO items(kind,name,type,example,sort) VALUES(?,?,?,?,?)", ("cold", n, "", 0, i))
        else:
            c.execute("UPDATE items SET sort=? WHERE kind='cold' AND active=1 AND LOWER(name)=LOWER(?)", (i, n))

def tasks_for(c, d):
    wd = date.fromisoformat(d).weekday()
    out = []
    rows = [dict(t) for t in c.execute("SELECT * FROM tasks WHERE active=1 AND start_date<=? ORDER BY due_time IS NULL, due_time, id", (d,))]
    # one query for all ticks instead of 1-2 per task (DB is cross-region, every round trip costs ~100ms)
    done_on = {r["task_id"]: dict(staff=r["staff"], at=r["at"]) for r in c.execute("SELECT task_id,staff,at FROM task_done WHERE date=?", (d,))}
    ever_done = None
    for t in rows:
        if t["repeat"] == "weekly" and t["weekday"] != wd: continue
        if t["repeat"] == "once" and t["start_date"] != d:
            # carry an undone one-off forward to later days
            if d != today(): continue
            if ever_done is None:
                ever_done = {r["task_id"] for r in c.execute("SELECT DISTINCT task_id FROM task_done td JOIN tasks t ON t.id=td.task_id WHERE t.repeat='once' AND t.active=1")}
            if t["id"] in ever_done: continue
        t["done"] = done_on.get(t["id"])
        out.append(t)
    return out

FOOD_STAGES = {"cook": ("Cooking (core)", "core"), "reheat": ("Reheating (core)", "core"), "hothold": ("Hot holding", "hot"),
               "coldhold": ("Cold holding", "fridge"), "chilled": ("Receiving chilled", "fridge"), "frozen": ("Receiving frozen", "freezer")}
HOTBOX_MAX_H = 2

def day_state(d, extras=True, conn=None):
    """Read one day. Pass conn to share the caller's connection; otherwise this function returns its own."""
    c = conn if conn is not None else db()
    try:
        items = [dict(r) for r in c.execute("SELECT * FROM items WHERE active=1 ORDER BY kind, sort, id")]
        logs = [dict(r, data=json.loads(r["data"])) for r in c.execute("SELECT * FROM logs WHERE date=? ORDER BY at", (d,))]
        tasks = tasks_for(c, d)
        lock = c.execute("SELECT * FROM days WHERE date=?", (d,)).fetchone()
        shifts = [dict(r) for r in c.execute("SELECT * FROM shifts WHERE date=? ORDER BY start_at", (d,))]
        ex = {}
        if extras:
            ex["food"] = [dict(r) for r in c.execute("SELECT * FROM food_temps WHERE date=? ORDER BY at", (d,))]
            ex["hotbox"] = [dict(r) for r in c.execute("SELECT * FROM hotbox_items WHERE date=? OR (out_at IS NULL AND date<=?) ORDER BY time_in", (d, d))]
            ex["discards"] = [dict(r) for r in c.execute("SELECT * FROM discards WHERE date=? ORDER BY at", (d,))]
            ex["cold_items"] = [dict(r) for r in c.execute("SELECT * FROM cold_items WHERE date=? OR (out_at IS NULL AND date<=?) ORDER BY time_in", (d, d))]
        state = {**ex, "now": now().strftime("%Y-%m-%d %H:%M:%S"), "food_stages": FOOD_STAGES, "hotbox_max_h": HOTBOX_MAX_H, "pg": PG,"date": d, "today": today(), "items": items, "logs": logs, "tasks": tasks, "tanks": TANKS,
                "rules": RULES, "locked": dict(lock) if lock else None, "shifts": shifts, "summary": summarise(items, logs, tasks, ex.get("food"))}
        return kitchen_shifts.attach_day_state(state, c)
    finally:
        if conn is None: c.close()

def shift_hours(a, b):
    f = "%Y-%m-%d %H:%M:%S"
    return round((datetime.strptime(b, f) - datetime.strptime(a, f)).total_seconds() / 3600, 2)

def summarise(items, logs, tasks, food=None):
    def has(kind, ref): return any(l["kind"] == kind and l["ref"] == ref for l in logs)
    tabs = {}
    for tab in ("kitchen", "shop"):
        tt = [t for t in tasks if t["tab"] == tab]
        if tab == "kitchen":
            req = [("ktemp", str(i["id"]), i["name"]) for i in items if i["kind"] == "kcheck"]
        else:
            req = [("stemp", str(i["id"]), i["name"]) for i in items if i["kind"] in ("fridge", "freezer")] + \
                  [("fuel", t, "Tank " + t) for t in TANKS]
        missing = [n for k, r, n in req if not has(k, r)]
        done = sum(1 for t in tt if t["done"]) + len(req) - len(missing)
        tabs[tab] = {"tasks_done": sum(1 for t in tt if t["done"]), "tasks_total": len(tt),
                     "missing": missing, "progress": round(100 * done / max(1, len(tt) + len(req)))}
    alerts = [f'{l["data"].get("name")}: {l["data"].get("temp")}°C' for l in logs if l["bad"]]
    alerts += [f'Tank {l["ref"]}: water {l["data"].get("water_mm")}mm' for l in logs if l["kind"] == "fuel" and l["data"].get("water") == "yes"]
    alerts += [f'{f["food"]} ({FOOD_STAGES.get(f["stage"], (f["stage"],))[0]}): {f["temp"]}°C' for f in (food or []) if f["bad"]]
    return {"tasks_done": sum(v["tasks_done"] for v in tabs.values()), "tasks_total": sum(v["tasks_total"] for v in tabs.values()),
            "missing": sum(len(v["missing"]) for v in tabs.values()), "alerts": alerts, "tabs": tabs}

AREAS = {"kitchen": "Kitchen", "shop": "Shop", "both": "Kitchen + Shop"}

def snapshot(ds, area):
    """Full record of the day for one area (kitchen/shop) or both."""
    tabs = ["kitchen", "shop"] if area == "both" else [area]
    L = ds["logs"]; units = {str(i["id"]): i for i in ds["items"]}
    tk = {"kitchen": ("ktemp",), "shop": ("stemp",)}
    temps = []
    for t in tabs:
        for l in L:
            if l["kind"] in tk[t]:
                temps.append({"area": t, "unit": l["data"].get("name") or units.get(l["ref"], {}).get("name", "?"), "type": l["data"].get("type"),
                              "temp": l["data"].get("temp"), "ok": not l["bad"], "at": l["at"][11:16], "staff": l["staff"], "action": l["data"].get("action")})
    jobs = [{"area": t["tab"], "title": t["title"], "done": bool(t["done"]), "by": (t["done"] or {}).get("staff"), "at": ((t["done"] or {}).get("at") or "")[11:16]}
            for t in ds["tasks"] if t["tab"] in tabs]
    pick = lambda k: [dict(l["data"], staff=l["staff"], at=l["at"][11:16]) for l in L if l["kind"] == k]
    snap = {"date": ds["date"], "area": area, "temps": temps, "jobs": jobs,
            "not_logged": sum((ds["summary"]["tabs"][t]["missing"] for t in tabs), []),
            "shifts": [x for x in ds["shifts"] if area == "both" or x["area"] in (area, "")]}
    if "kitchen" in tabs:
        snap.update(prep=pick("prep"), hotbox=pick("hotbox"), tomorrow=pick("tomorrow"))
        snap["food_temps"] = [{"food": f["food"], "stage": FOOD_STAGES.get(f["stage"], (f["stage"],))[0], "temp": f["temp"], "ok": not f["bad"],
                               "action": f["action"], "at": (f["at"] or "")[11:16], "staff": f["staff"]} for f in ds.get("food", [])]
        snap["hotbox_items"] = [{"box": x["box"], "item": x["item"], "qty": x["qty"], "in": (x["time_in"] or "")[11:16], "out": (x["out_at"] or "")[11:16],
                                 "outcome": x["outcome"] or "in hot box", "staff": x["staff"]} for x in ds.get("hotbox", []) if x["date"] == ds["date"]]
        snap["discards"] = [{"item": x["item"], "qty": x["qty"], "reason": x["reason"], "at": (x["at"] or "")[11:16], "staff": x["staff"]} for x in ds.get("discards", [])]
        snap["cold_items"] = [{"item": x["item"], "qty": x["qty"], "in": (x["time_in"] or "")[11:16], "out": (x["out_at"] or "")[11:16],
                               "temp": x["temp"], "ok": not x["bad"], "action": x["action"], "outcome": x["outcome"] or "in cold holding",
                               "staff": x["staff"]} for x in ds.get("cold_items", []) if x["date"] == ds["date"]]
    if "shop" in tabs: snap["fuel"] = [dict(l["data"], tank=l["ref"], staff=l["staff"], at=l["at"][11:16]) for l in L if l["kind"] == "fuel"]
    alerts = [f'{t["unit"]}: {t["temp"]}°C' for t in temps if not t["ok"]]
    alerts += [f'{f["food"]} ({f["stage"]}): {f["temp"]}°C' for f in snap.get("food_temps", []) if not f["ok"]]
    alerts += [f'Tank {f["tank"]}: WATER {f.get("water_mm")}mm' for f in snap.get("fuel", []) if f.get("water") == "yes"]
    snap["alerts"] = alerts
    return snap

def snapshot_html(sub, snap, standalone=False):
    e = lambda v: H_.escape(str(v if v is not None else ""))
    def table(head, rows):
        if not rows: return '<p style="color:#666">None.</p>'
        th = "".join(f'<th style="text-align:left;padding:6px;border-bottom:2px solid #C62828">{e(h)}</th>' for h in head)
        trs = "".join("<tr>" + "".join(f'<td style="padding:6px;border-bottom:1px solid #eee;{st}">{v}</td>' for v, st in r) + "</tr>" for r in rows)
        return f'<table style="border-collapse:collapse;width:100%;font-size:14px"><tr>{th}</tr>{trs}</table>'
    ok = lambda b: ("✅ OK", "color:#2E7D32;font-weight:700") if b else ("⚠ ALERT", "color:#C62828;font-weight:700")
    h2 = lambda t: f'<h2 style="font-size:18px;margin:22px 0 6px;color:#C62828">{t}</h2>'
    out = [f'<h1 style="font-size:22px;margin:0">Silkwood daily log – {e(snap["date"])} – {e(AREAS.get(sub["area"], sub["area"]))}</h1>',
           f'<p style="margin:4px 0 14px">Submitted by <b>{e(sub["staff"])}</b> at {e(sub["at"])}</p>']
    if snap["alerts"]:
        out.append('<div style="background:#C62828;color:#fff;padding:12px 14px;border-radius:8px;font-weight:700">⚠ ALERTS – tell the manager<br>' + "<br>".join(e(a) for a in snap["alerts"]) + "</div>")
    else: out.append('<div style="background:#E8F5E9;color:#2E7D32;padding:12px 14px;border-radius:8px;font-weight:700">✅ No alerts</div>')
    if snap["not_logged"]: out.append(f'<p style="color:#C62828;font-weight:700">Not logged: {e(", ".join(snap["not_logged"]))}</p>')
    out.append(h2("🌡 Temperatures") + table(["Unit", "Temp", "Result", "Time", "By"], [[(e(t["unit"]), ""), (e(t["temp"]) + "°C", ""), (ok(t["ok"])[0] + (" – " + e(t["action"]) if t.get("action") else ""), ok(t["ok"])[1]), (e(t["at"]), ""), (e(t["staff"]), "")] for t in snap["temps"]]))
    out.append(h2("✅ Jobs") + table(["Job", "Status", "By"], [[(e(j["title"]), ""), ("✓ Done " + e(j["at"]), "color:#2E7D32;font-weight:700") if j["done"] else ("✗ Not done", "color:#C62828;font-weight:700"), (e(j["by"]), "")] for j in snap["jobs"]]))
    if "prep" in snap:
        out.append(h2("🍳 Prep") + table(["Item", "Qty", "Prepped", "Use by", "By"], [[(e(r.get("item")), ""), (e(r.get("qty")), ""), (e(r.get("time")), ""), (e(r.get("use_by")), ""), (e(r["staff"]), "")] for r in snap["prep"]]))
        out.append(h2("🔥 Hot box") + table(["Hot box", "Item", "Qty", "In", "Discard", "By"], [[(e(r.get("box")), ""), (e(r.get("item")), ""), (e(r.get("qty")), ""), (e(r.get("time")), ""), (e(r.get("discard")), ""), (e(r["staff"]), "")] for r in snap["hotbox"]]))
        out.append(h2("📋 For tomorrow") + table(["Item", "Qty / note", "By"], [[(e(r.get("item")), ""), (e(r.get("qty")), ""), (e(r["staff"]), "")] for r in snap["tomorrow"]]))
    if snap.get("food_temps") is not None:
        out.append(h2("🍗 Food temps") + table(["Food", "Stage", "Temp", "Result", "Time", "By"], [[(e(f["food"]), ""), (e(f["stage"]), ""), (e(f["temp"]) + "°C", ""), (ok(f["ok"])[0] + (" – " + e(f["action"]) if f.get("action") else ""), ok(f["ok"])[1]), (e(f["at"]), ""), (e(f["staff"]), "")] for f in snap["food_temps"] if f["stage"] != "Cold holding"]))
        out.append(h2("❄ Cold holding") + table(["Food", "Temp", "Result", "Time", "By"], [[(e(f["food"]), ""), (e(f["temp"]) + "°C", ""), (ok(f["ok"])[0] + (" – " + e(f["action"]) if f.get("action") else ""), ok(f["ok"])[1]), (e(f["at"]), ""), (e(f["staff"]), "")] for f in snap["food_temps"] if f["stage"] == "Cold holding"]))
        if snap.get("cold_items") is not None:
            out.append(h2("❄ Cold holding activity") + table(["Food", "Qty", "In", "Temp", "Result", "Out", "By"], [[(e(x["item"]), ""), (e(x["qty"]), ""), (e(x["in"]), ""), (e(x["temp"]) + "°C", ""), (ok(x["ok"])[0] + (" – " + e(x["action"]) if x.get("action") else ""), ok(x["ok"])[1]), (e(x["outcome"]) + (" " + e(x["out"]) if x.get("out") else ""), ""), (e(x["staff"]), "")] for x in snap["cold_items"]]))
        out.append(h2("🔥 Hot box items") + table(["Box", "Item", "Qty", "In", "Out", "Result", "By"], [[(e(x["box"]), ""), (e(x["item"]), ""), (e(x["qty"]), ""), (e(x["in"]), ""), (e(x["out"]), ""), (e(x["outcome"]), ""), (e(x["staff"]), "")] for x in snap.get("hotbox_items", [])]))
        out.append(h2("🗑 Discards") + table(["Item", "Qty", "Reason", "Time", "By"], [[(e(x["item"]), ""), (e(x["qty"]), ""), (e(x["reason"]), ""), (e(x["at"]), ""), (e(x["staff"]), "")] for x in snap.get("discards", [])]))
    if "fuel" in snap:
        out.append(h2("⛽ Fuel water check") + table(["Tank", "Result", "Time", "By"], [[(e(f["tank"]), ""), ("⚠ WATER " + e(f.get("water_mm")) + "mm" + (f' · fuel {e(f.get("fuel_l"))}L' if f.get("fuel_l") else ""), "color:#C62828;font-weight:700") if f.get("water") == "yes" else ("No water" + (f' · fuel {e(f.get("fuel_l"))}L' if f.get("fuel_l") else ""), "color:#2E7D32"), (e(f["at"]), ""), (e(f["staff"]), "")] for f in snap["fuel"]]))
    hm = lambda t: (t or "")[11:16] or "on shift"
    out.append(h2("🕒 Shifts") + table(["Name", "Area", "Start", "End", "Hours"], [[(e(x["staff"]), ""), (e(AREAS.get(x["area"], x["area"])), ""), (e(hm(x["start_at"])), ""), (e(hm(x["end_at"])), ""), (e(x["hours"]), "")] for x in snap["shifts"]]))
    body = f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:760px;margin:0 auto;color:#111;padding:16px">{"".join(out)}</div>'
    if not standalone: return body
    em = {"sent": "✅ Email sent", "failed": "⚠ Email failed", "not_configured": "Email not configured", "sending": "Email sending…"}.get(sub["email_status"], sub["email_status"])
    bar = f'<div class="np" style="background:#C62828;color:#fff;padding:10px 16px;display:flex;gap:10px;align-items:center;font-family:system-ui"><b style="flex:1">{e(em)}</b><button onclick="print()" style="font-size:17px;padding:10px 18px;border:0;border-radius:10px;font-weight:700">🖨 Print</button><button onclick="history.length>1?history.back():close()" style="font-size:17px;padding:10px 18px;border:0;border-radius:10px">Close</button></div>'
    return f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Silkwood log {e(snap["date"])}</title><style>@media print{{.np{{display:none}}}}</style></head><body style="margin:0">{bar}{body}</body></html>'

def smtp_session(host, port, user, pw, action=None):
    """Connect + login (+ action). Tries the configured port, then the other Gmail port (465 SSL <-> 587 STARTTLS).
    Raises RuntimeError('<Type> at <step> on <port>: <msg>; ...') with every attempt if all fail. Never includes the password."""
    pw = re.sub(r"\s+", "", pw or "").strip('"').strip("'")  # app passwords are often pasted as 'abcd efgh ijkl mnop'
    errs = []
    for p in dict.fromkeys([port] + ([587, 465] if "gmail" in host else [])):
        step = "connect"
        try:
            if p == 465: srv = smtplib.SMTP_SSL(host, p, timeout=30, context=ssl.create_default_context())
            else:
                srv = smtplib.SMTP(host, p, timeout=30); step = "ehlo"; srv.ehlo()
                if srv.has_extn("starttls"): step = "starttls"; srv.starttls(context=ssl.create_default_context()); srv.ehlo()
            with srv:
                step = "login"
                if user: srv.login(user, pw)
                step = "send"
                if action: action(srv)
            return p
        except Exception as ex:
            errs.append(f"{type(ex).__name__} at {step} on {p}: {str(ex).replace(pw, '***') if pw else ex}"[:200])
    raise RuntimeError("; ".join(errs))

def send_email(sub_id, subject, html_body):
    host, port = os.environ.get("SMTP_HOST", "").strip(), int(os.environ.get("SMTP_PORT") or 587)
    user, pw = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_PASS", "")
    to = os.environ.get("MAIL_TO", "").strip() or "silkwoodup@gmail.com"
    def set_status(st, err=""):
        if sub_id is None: return
        c = db()
        try:
            c.execute("UPDATE submissions SET email_status=?, email_error=? WHERE id=?", (st, err[:300], sub_id)); c.commit()
        finally: c.close()
    if not host:
        set_status("not_configured"); return "not_configured", ""
    step = "build"
    try:
        m = EmailMessage(); m["Subject"] = subject; m["From"] = os.environ.get("MAIL_FROM") or user or "silkwood@localhost"; m["To"] = to
        m.set_content("This email is HTML. Open it in a mail app that shows HTML."); m.add_alternative(html_body, subtype="html")
        step = "connect"
        smtp_session(host, port, user, pw, lambda srv: srv.send_message(m))
        set_status("sent"); return "sent", to
    except Exception as ex:
        msg = str(ex)
        if isinstance(ex, smtplib.SMTPAuthenticationError) or " at login" in msg:
            msg += " (Gmail rejected the login: SMTP_PASS must be a 16-letter Google App Password for SMTP_USER)"
        set_status("failed", msg[:300]); return "failed", msg[:300]

def webhook_payload(sub, snap):
    return {"date": snap["date"], "area": sub["area"], "submitted_by": sub["staff"], "submitted_at": sub["at"],
            "alerts": snap["alerts"], "not_logged": snap["not_logged"], "temperatures": snap["temps"],
            "jobs_done": [j for j in snap["jobs"] if j["done"]], "jobs_not_done": [j for j in snap["jobs"] if not j["done"]],
            "prep": snap.get("prep", []), "hotbox_rotation": snap.get("hotbox", []), "fuel": snap.get("fuel", []),
            "food_temps": snap.get("food_temps", []), "hotbox_items": snap.get("hotbox_items", []), "cold_items": snap.get("cold_items", []), "discards": snap.get("discards", []),
            "shifts": snap["shifts"], "cold_holding": [f for f in snap.get("food_temps", []) if f["stage"] == "Cold holding"],
            "final": bool(sub.get("final")), "submissionType": "final" if sub.get("final") else "update"}

def day_submit(c, d, staff, area, final):
    """Save a day submission + queue email/webhook. Updates (final=False) do NOT lock the day;
    the final (closing) submit always covers the whole day (both areas) and locks it."""
    ts = now().strftime("%Y-%m-%d %H:%M:%S")
    ds = day_state(d, conn=c); s = ds["summary"]; s["shifts"] = ds["shifts"]
    if final: area = "both"
    elif area not in AREAS: area = "both"
    if final: c.execute("INSERT INTO days VALUES(?,?,?,?)", (d, staff, ts, json.dumps(s)))
    snap = snapshot(ds, area)
    sid = c.execute("INSERT INTO submissions(date,area,staff,at,snapshot,email_status) VALUES(?,?,?,?,?,?) RETURNING id",
                    (d, area, staff, ts, json.dumps(snap), "sending" if final else "skipped_update")).fetchone()["id"]
    sub = {"area": area, "staff": staff, "at": ts, "final": final}
    hook = lambda: threading.Thread(target=post_webhook, args=(sid, webhook_payload(sub, snap)), daemon=True).start()
    if not final: return [hook]  # one email per day: daytime updates only go to the webhook
    subj = f"Silkwood daily log – {d} – {'FULL DAY (closing)' if final else AREAS[area] + ' update'} – submitted by {staff}"
    return [lambda: threading.Thread(target=send_email, args=(sid, subj, snapshot_html(sub, snap)), daemon=True).start(),
            lambda: threading.Thread(target=post_webhook, args=(sid, webhook_payload(sub, snap)), daemon=True).start()]

def final_day_log(d, staff, fallback="Closing"):
    """Lock the day and send the closing email + webhook (same path as Submit end of day log).
    fallback is used only when staff is blank. Auto-submit passes fallback='' so a missing name stays blank."""
    name = (staff or "").strip()[:40]
    if not name: name = (fallback or "").strip()[:40]
    c = db()
    try:
        if c.execute("SELECT 1 FROM days WHERE date=?", (d,)).fetchone(): return "already_submitted"
        after = day_submit(c, d, name, "both", True); c.commit()
    except Exception as e:
        msg = f"{type(e).__name__} {e}".lower()
        if "unique" in msg or "duplicate" in msg: return "already_submitted"  # another worker already locked this date
        return "failed " + type(e).__name__
    finally: c.close()
    for f in after: f()
    return "sent"

_auto_lock = threading.Lock()
_auto_done = set()  # dates already settled this process; the database is what makes a restart idempotent

def auto_final_dates(when):
    """Brisbane calendar dates whose 8:30pm cutoff has passed. Today is included only at or after 8:30pm.
    Yesterday is included so a process that was asleep at 8:30 still sends that day's final (one day only)."""
    if when.tzinfo is None: when = when.replace(tzinfo=TZ)
    when = when.astimezone(TZ)
    dates = [(when.date() - timedelta(days=1)).isoformat()]
    if (when.hour, when.minute) >= AUTO_FINAL_AT: dates.append(when.date().isoformat())
    return dates

def final_logged(c, d):
    """True when this date already has a closing final: the day is locked, or a final submission exists
    (including after a manager reopen, so auto-submit does not send a second email)."""
    if c.execute("SELECT 1 FROM days WHERE date=?", (d,)).fetchone(): return True
    return c.execute(
        "SELECT 1 FROM submissions WHERE date=? AND email_status IS NOT NULL AND email_status!=? LIMIT 1",
        (d, "skipped_update")).fetchone() is not None

def latest_staff_name(c, d):
    """Most recent real name already saved for this date. Does not invent a name."""
    best_n, best_t = "", ""
    queries = [
        "SELECT staff AS n, at AS t FROM logs WHERE date=?",
        "SELECT staff AS n, at AS t FROM food_temps WHERE date=?",
        "SELECT staff AS n, at AS t FROM hotbox_items WHERE date=?",
        "SELECT out_by AS n, out_at AS t FROM hotbox_items WHERE date=? AND out_by IS NOT NULL",
        "SELECT staff AS n, at AS t FROM discards WHERE date=?",
        "SELECT staff AS n, at AS t FROM task_done WHERE date=?",
        "SELECT staff AS n, COALESCE(end_at, start_at) AS t FROM shifts WHERE date=?",
        "SELECT staff AS n, at AS t FROM audit WHERE date=?",
        "SELECT staff AS n, at AS t FROM submissions WHERE date=?",
        "SELECT staff AS n, COALESCE(out_at, at) AS t FROM cold_items WHERE date=?",
        "SELECT out_by AS n, out_at AS t FROM cold_items WHERE date=? AND out_by IS NOT NULL",
    ]
    skip = {"closing", "manager"}
    for sql in queries:
        for r in c.execute(sql, (d,)):
            n = (r["n"] or "").strip()
            t = r["t"] or ""
            if not n or n.lower() in skip or n.upper().startswith("TEST"): continue
            if t >= best_t: best_n, best_t = n[:40], t
    return best_n

def auto_final_one(d):
    if d in _auto_done: return "already_submitted"
    c = db()
    try:
        if final_logged(c, d):
            _auto_done.add(d); return "already_submitted"
        staff = latest_staff_name(c, d)
    finally: c.close()
    result = final_day_log(d, staff, fallback="")
    if result in ("sent", "already_submitted"): _auto_done.add(d)
    if result != "already_submitted": print(f"auto final {d}: {result}", flush=True)
    return result

def maybe_auto_final(when=None):
    """If 8:30pm Brisbane has passed and that date has no final, submit it through final_day_log."""
    if not _auto_lock.acquire(blocking=False): return []
    try:
        return [auto_final_one(d) for d in auto_final_dates(when or now())]
    finally: _auto_lock.release()

def _auto_final_loop():
    while True:
        try: maybe_auto_final()
        except Exception as ex: print(f"auto final: {type(ex).__name__}", flush=True)
        time.sleep(30)

def start_auto_final():
    threading.Thread(target=_auto_final_loop, name="auto-final", daemon=True).start()

def add_cold_item(c, d, staff, ts, b):
    """Log a cold-holding item the same way hot-box activity is logged, plus its temperature.
    Above 5°C is flagged (fridge rule). Also writes food_temps so the existing cold-holding email/webhook stays filled."""
    item = (b.get("item") or "").strip()[:60]
    if not item: return "item required"
    try: temp = float(b.get("temp"))
    except (TypeError, ValueError): return "temperature required"
    tin = b.get("time_in") or ts[11:16]
    if not re.fullmatch(r"\d{2}:\d{2}", str(tin)): return "time must be HH:MM"
    bad = is_bad("fridge", temp)
    action = (b.get("action") or "")[:120] or None
    c.execute("INSERT INTO cold_items(date,item,qty,time_in,temp,bad,action,staff,at) VALUES(?,?,?,?,?,?,?,?,?)",
              (d, item, str(b.get("qty") or "")[:12], f"{d} {tin}:00", temp, bad, action, staff, ts))
    c.execute("INSERT INTO food_temps(date,food,stage,temp,bad,action,staff,at) VALUES(?,?,?,?,?,?,?,?)",
              (d, item, "coldhold", temp, bad, action, staff, ts))
    return None

def post_webhook(sub_id, payload):
    """POST JSON to WEBHOOK_URL with Authorization: WEBHOOK_AUTH. Returns a short status string (no secrets)."""
    import urllib.request, urllib.error
    url = os.environ.get("WEBHOOK_URL", "").strip()
    auth = re.sub(r"^\s*Authorization:\s*", "", os.environ.get("WEBHOOK_AUTH", ""), flags=re.I).strip()
    if not url: st = "not_configured"
    else:
        hd = {"Content-Type": "application/json", "User-Agent": "silkwood-dashboard"}
        if auth: hd["Authorization"] = auth
        try:
            with urllib.request.urlopen(urllib.request.Request(url, json.dumps(payload).encode(), hd, method="POST"), timeout=20) as r:
                st = f"sent {r.status}"
        except urllib.error.HTTPError as e: st = f"failed HTTP {e.code}"
        except Exception as e: st = f"failed {type(e).__name__}"
    if sub_id is not None:
        c = db()
        try:
            c.execute("UPDATE submissions SET webhook_status=? WHERE id=?", (st, sub_id)); c.commit()
        finally: c.close()
    return st

CLOSING_TASKS = ['coffee_cleaned','coffee_milk','coffee_cups','coffee_sugar','coffee_water','coffee_tray',
    'hotbox_pans','hotbox_interior','hotbox_glass','hotbox_exterior','hotbox_papers',
    'toilet_cleaned','toilet_towels','toilet_rolls','toilet_bins','toilet_floors','outside_bins','outside_buckets',
    'kitchen_floor','kitchen_fryers_off','kitchen_oil_filter','kitchen_benches','kitchen_crumbs','kitchen_hotplate',
    'kitchen_switches','kitchen_coolroom','kitchen_bin','kitchen_expired','eod_shift','eod_pos','eod_pump_photos','eod_dip_photos',
    'lock_pumps','lock_cigs','lock_float','lock_ice']
CLOSING_PAPERS = ['cairnsPost','courierMail','saturdayMail','sundayMail','australian','weekendPost','weekendAustralian']
# Kitchen Daily Checklist. Ids are the webhook task keys; the second field is the staff-facing label (also in index.html).
KITCHEN_TASKS = [
    ("bacon", "Check there’s enough cut bacon ready for tomorrow"),
    ("crumbed_fish", "Check there’s enough crumbed fish"),
    ("fried_topup", "Top up empty fried food items and defrost anything that’s missing"),
    ("kabana", "Cut kabana"),
    ("trifle", "Check trifle — keep stock under 2"),
    ("oil_fryer", "Clean the oil fryer if needed"),
    ("chicken_fryer", "Clean the chicken oil fryer"),
    ("defrost_fish", "Defrost fish if needed"),
    ("chicken_buckets", "Top up chicken buckets if needed (wings, drumsticks and thighs)"),
]
KITCHEN_IDS = [k for k, _ in KITCHEN_TASKS]

PHOTO_MAX = 1_500_000      # bytes after browser resize (~1600px JPEG q0.7 is usually 150-500 KB)
PHOTO_PER_KIND = 10
def public_base():
    return (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "https://silkwood-dashboard.onrender.com").rstrip("/")

def photo_upload(b):
    import base64, secrets
    kind = b.get("kind")
    if kind not in ("pump", "dip"): return 400, {"error": "kind must be pump or dip"}
    try: raw = base64.b64decode(str(b.get("data") or ""), validate=True)
    except Exception: return 400, {"error": "bad image data"}
    if not raw: return 400, {"error": "empty image"}
    if len(raw) > PHOTO_MAX: return 413, {"error": "photo too large after resize (max 1.5 MB)"}
    if not (raw[:3] == b"\xff\xd8\xff" and raw[-2:] == b"\xff\xd9"): return 415, {"error": "only JPEG photos are accepted"}
    pid = secrets.token_urlsafe(24)
    c = db(); ts = now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        c.execute("DELETE FROM closing_photos WHERE submitted=0 AND at<?", ((now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),))
        c.execute("INSERT INTO closing_photos(id,kind,mime,size,data,staff,at,submitted) VALUES(?,?,?,?,?,?,?,0)",
                  (pid, kind, "image/jpeg", len(raw), raw, str(b.get("staff") or "")[:40], ts))
        c.commit()
    finally: c.close()
    return 200, {"ok": True, "id": pid, "url": f"{public_base()}/p/{pid}.jpg", "size": len(raw)}

def staff_pins():
    """Optional per-staff PINs from env STAFF_PINS="Name:1234,Other:5678" (server-side only, never sent to the browser)."""
    out = {}
    for part in os.environ.get("STAFF_PINS", "").split(","):
        n, _, pin = part.partition(":")
        if n.strip() and pin.strip(): out[n.strip()] = pin.strip()
    return out

FIXED_STAFF = ["Manasa", "Ramandeep", "Gayana", "Ash", "Vadana"]  # always listed (plus env STAFF_NAMES="A,B")

def known_staff():
    """Staff list = everyone with activity in the last 120 days (shifts, ticks, logs, activity) + STAFF_PINS names. TEST names excluded."""
    since = (now() - timedelta(days=120)).date().isoformat(); names = set(staff_pins())
    c = db()
    try:
        for t in ("shifts", "task_done", "logs", "audit"):
            for r in c.execute(f"SELECT DISTINCT staff FROM {t} WHERE date>=?", (since,)):
                n = (r["staff"] or "").strip()
                if n and not n.upper().startswith("TEST"): names.add(n)
    finally: c.close()
    pins = staff_pins(); fixed = FIXED_STAFF + [x.strip() for x in os.environ.get("STAFF_NAMES", "").split(",") if x.strip()]
    seen = {}
    for n in fixed + sorted(names):  # fixed spelling wins; dedupe case-insensitively
        if n.strip().lower() != "manager": seen.setdefault(n.strip().lower(), n.strip())
    return [{"name": n, "pin": n in pins} for n in sorted(seen.values(), key=str.lower)]

def check_staff(b):
    """Submissions must name a listed staff member (and their PIN if one is set). Returns (name, error)."""
    import hmac
    n = str(b.get("staffName") or "").strip()
    if not n: return None, "Tap your name to say who is submitting."
    if n not in {s["name"] for s in known_staff()}: return None, "Pick your name from the staff list."
    pin = staff_pins().get(n)
    if pin and not hmac.compare_digest(str(b.get("staffPin") or "").strip(), pin): return None, "Wrong PIN for " + n + "."
    return n[:60], None

def closing_submit(b):
    """Validate the Closing Checklist and forward it server-side (same payload as the Apps Script form).
    The webhook URL and bearer key live only in env (CLOSING_WEBHOOK_URL / CLOSING_WEBHOOK_KEY)."""
    import urllib.request, urllib.error
    d = str(b.get("checklistDate") or "").strip(); staff = str(b.get("staffName") or "").strip()[:60]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d): return 400, {"error": "Choose the checklist date."}
    staff, err = check_staff(b)
    if err: return 400, {"error": err, "staff": True}
    tasks_in = b.get("tasks") if isinstance(b.get("tasks"), dict) else {}
    tasks = {}
    for k in CLOSING_TASKS:
        v = str(tasks_in.get(k) or "").strip().lower(); v = "na" if v == "n/a" else v
        if v not in ("done", "na"): return 400, {"error": f"Mark Done or N/A for every task (missing: {k})"}
        tasks[k] = v
    cm_in = b.get("taskComments") if isinstance(b.get("taskComments"), dict) else {}
    comments = {k: str(cm_in[k]).strip()[:300] for k in CLOSING_TASKS if str(cm_in.get(k) or "").strip()}
    papers = {}
    for k in CLOSING_PAPERS:
        v = str(b.get(k) if b.get(k) is not None else "").strip()
        if not v: papers[k] = 0; continue
        if not re.fullmatch(r"\d{1,4}", v): return 400, {"error": "Invalid newspaper quantity"}
        papers[k] = int(v)
    ph_in = b.get("photos") if isinstance(b.get("photos"), dict) else {}
    photos = {"pump": [], "dip": []}; ids = []
    c = db()
    try:
        for kind in ("pump", "dip"):
            lst = ph_in.get(kind) or []
            if not isinstance(lst, list) or len(lst) > PHOTO_PER_KIND: return 400, {"error": f"up to {PHOTO_PER_KIND} {kind} photos"}
            for pid in lst:
                pid = str(pid)
                if not re.fullmatch(r"[A-Za-z0-9_-]{32}", pid) or not c.execute("SELECT 1 FROM closing_photos WHERE id=? AND kind=?", (pid, kind)).fetchone():
                    return 400, {"error": f"a {kind} photo is missing, please re-add it"}
                photos[kind].append(f"{public_base()}/p/{pid}.jpg"); ids.append(pid)
    finally: c.close()
    test = b.get("test") is True
    body = {"type": "closing_checklist", "site": "United Silkwood", "checklistDate": d, "staffName": staff,
            "tasks": tasks, "taskComments": comments, "newspapers": papers,
            "dayComments": str(b.get("dayComments") or "").strip()[:1000],
            "submittedAt": datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "source": "silkwood_dashboard",
            "photos": photos, "pumpPhotoCount": len(photos["pump"]), "dipPhotoCount": len(photos["dip"])}
    if test: body.update({"test": True, "dayComments": "TEST ONLY - do not lodge iDeliver returns. " + body["dayComments"]})
    url = os.environ.get("CLOSING_WEBHOOK_URL", "").strip(); key = os.environ.get("CLOSING_WEBHOOK_KEY", "").strip()
    if not url or not key: return 503, {"error": "Closing checklist is not configured on the server"}
    hd = {"Content-Type": "application/json", "User-Agent": "silkwood-dashboard", "Authorization": "Bearer " + key}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), hd, method="POST"), timeout=25) as r:
            st = f"sent {r.status}"; ok = 200 <= r.status < 300
    except urllib.error.HTTPError as e: st, ok = f"failed HTTP {e.code}", False
    except Exception as e: st, ok = f"failed {type(e).__name__}", False
    if ok and ids:
        c = None
        try:
            c = db()
            for pid in ids: c.execute("UPDATE closing_photos SET submitted=1 WHERE id=?", (pid,))
            c.commit()
        except Exception: pass
        finally:
            if c is not None: c.close()
    c = None
    try:
        c = db()
        c.execute("INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)",
            (d, now().strftime("%Y-%m-%d %H:%M:%S"), staff, "closing" + ("-test" if test else ""), json.dumps({"status": st, "newspapers": papers, "pumpPhotos": len(photos["pump"]), "dipPhotos": len(photos["dip"])})[:500]))
        c.commit()
    except Exception: pass
    finally:
        if c is not None: c.close()
    return (200, {"ok": True, "status": st, "staff": staff}) if ok else (502, {"error": "Webhook " + st + ". Try again."})

def kitchen_submit(b):
    """Validate the Kitchen Daily Checklist and forward it server-side.
    The webhook URL and bearer key live only in env (KITCHEN_WEBHOOK_URL / KITCHEN_WEBHOOK_KEY)."""
    import urllib.request, urllib.error
    d = str(b.get("checklistDate") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d): return 400, {"error": "Choose the checklist date."}
    staff, err = check_staff(b)
    if err: return 400, {"error": err, "staff": True}
    tasks_in = b.get("tasks") if isinstance(b.get("tasks"), dict) else {}
    tasks = {}
    for k in KITCHEN_IDS:
        v = str(tasks_in.get(k) or "").strip().lower(); v = "na" if v == "n/a" else v
        if v not in ("done", "na"): return 400, {"error": f"Mark Done or N/A for every task (missing: {k})"}
        tasks[k] = v
    cm_in = b.get("taskComments") if isinstance(b.get("taskComments"), dict) else {}
    comments = {k: str(cm_in[k]).strip()[:300] for k in KITCHEN_IDS if str(cm_in.get(k) or "").strip()}
    body = {"type": "kitchen_daily_checklist", "site": "United Silkwood", "checklistDate": d, "staffName": staff,
            "tasks": tasks, "taskComments": comments, "taskLabels": {k: lab for k, lab in KITCHEN_TASKS},
            "dayComments": str(b.get("dayComments") or "").strip()[:1000],
            "submittedAt": datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "source": "silkwood_dashboard"}
    url = os.environ.get("KITCHEN_WEBHOOK_URL", "").strip(); key = os.environ.get("KITCHEN_WEBHOOK_KEY", "").strip()
    if not url or not key: return 503, {"error": "Kitchen checklist is not configured on the server"}
    hd = {"Content-Type": "application/json", "User-Agent": "silkwood-dashboard", "Authorization": "Bearer " + key}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), hd, method="POST"), timeout=25) as r:
            st = f"sent {r.status}"; ok = 200 <= r.status < 300
    except urllib.error.HTTPError as e: st, ok = f"failed HTTP {e.code}", False
    except Exception as e: st, ok = f"failed {type(e).__name__}", False
    c = None
    try:
        c = db()
        c.execute("INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)",
            (d, now().strftime("%Y-%m-%d %H:%M:%S"), staff, "kitchen_daily", json.dumps({"status": st})[:500]))
        c.commit()
    except Exception: pass
    finally:
        if c is not None: c.close()
    return (200, {"ok": True, "status": st, "staff": staff}) if ok else (502, {"error": "Webhook " + st + ". Try again."})

FC_PRODUCTS = ("Diesel", "Unleaded", "Premium Unleaded")
def fleet_submit(b):
    """Fleet Card Pay, forwarded server-side. Fuel lines are optional; tillLookup tells the webhook to fill them from the sale.
    URL and bearer key come only from env (FLEET_CARD_WEBHOOK_URL / FLEET_CARD_WEBHOOK_KEY).
    Card number must be exactly 16 digits. Only the last 4 are ever stored or returned. dryRun=true validates without posting."""
    import urllib.request, urllib.error
    g = lambda k, d="": str(b.get(k) if b.get(k) is not None else d).strip()
    sales, card, exp = g("salesNumber"), re.sub(r"[\s-]+", "", g("cardNumber")), g("cardExpiry").replace(" ", "")
    sur, odo, notes = g("surcharge", "0") or "0", g("odo", "0") or "0", g("notes")[:500]
    staff, err = check_staff(b)
    if err: return 400, {"error": err, "staff": True}
    # Fuel lines are optional. An explicit `lines` array (including []) is used as sent.
    # Missing `lines` still accepts the legacy single fuelProduct/fuelLitres/fuelAmount shape when those amounts were sent.
    if "lines" in b and b.get("lines") is not None:
        raw = b.get("lines")
    elif any(g(k) for k in ("fuelLitres", "fuelAmount", "dieselLitres", "dieselAmount")):
        raw = [{"product": g("fuelProduct", "Diesel") or "Diesel", "litres": g("fuelLitres") or g("dieselLitres"), "amount": g("fuelAmount") or g("dieselAmount")}]
    else:
        raw = []
    if not isinstance(raw, list) or len(raw) > len(FC_PRODUCTS): return 400, {"error": "Choose at least one fuel"}
    num = r"\d{1,6}(\.\d{1,3})?"; lines = []
    for ln in raw:
        if not isinstance(ln, dict): return 400, {"error": "bad fuel line"}
        pr = str(ln.get("product") or "").strip(); li = str(ln.get("litres") or "").strip().lstrip("$"); am = str(ln.get("amount") or "").strip().lstrip("$")
        if pr not in FC_PRODUCTS: return 400, {"error": "Invalid fuel product"}
        if any(x["product"] == pr for x in lines): return 400, {"error": pr + " is listed twice"}
        if not li: return 400, {"error": "Missing litres for " + pr}
        if not am: return 400, {"error": "Missing amount for " + pr}
        if not re.fullmatch(num, li) or float(li) <= 0: return 400, {"error": pr + " litres must be a number above 0"}
        if not re.fullmatch(num, am) or float(am) <= 0: return 400, {"error": pr + " amount must be a number above 0"}
        lines.append({"product": pr, "litres": li, "amount": am})
    for k, v in (("salesNumber", sales), ("cardNumber", card), ("cardExpiry", exp)):
        if not v: return 400, {"error": "Missing " + k}
    if not re.fullmatch(r"[A-Za-z0-9-]{1,30}", sales): return 400, {"error": "Sales number looks wrong"}
    if not re.fullmatch(r"\d{16}", card): return 400, {"error": "Card number must be 16 digits"}
    m = re.fullmatch(r"(\d{2})/?(\d{2})", exp)
    if not m or not 1 <= int(m.group(1)) <= 12: return 400, {"error": "Card expiry must be MM/YY"}
    exp = m.group(1) + "/" + m.group(2)
    sur = sur.lstrip("$")
    if not re.fullmatch(num, sur): return 400, {"error": "Surcharge must be a number"}
    if not re.fullmatch(r"\d{1,9}", odo): return 400, {"error": "Odometer must be a whole number"}
    if lines:
        first = lines[0]; dsl = next((x for x in lines if x["product"] == "Diesel"), first)
        prod, litres, amount = first["product"], first["litres"], first["amount"]
        fuel_total = round(sum(float(x["amount"]) for x in lines), 2)
        if len(lines) > 1:  # spelled out in notes too, so a routine that ignores `lines` still sees every fuel
            notes = ("MULTIPLE FUELS - lodge every line: " + "; ".join(f'{x["product"]} {x["litres"]} L ${x["amount"]}' for x in lines) + "." + (" " + notes if notes else ""))[:800]
    else:
        prod = litres = amount = ""
        dsl = {"litres": "", "amount": ""}
        fuel_total = 0.0
    last4 = card[-4:]
    sub_at = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    body = {"type": "fleet_card_pay", "site": "United Silkwood", "merchantNumber": "174998", "salesNumber": sales,
            "cardNumber": card, "cardExpiry": exp, "fuelProduct": prod, "fuelLitres": litres, "fuelAmount": amount,
            "dieselLitres": dsl["litres"], "dieselAmount": dsl["amount"], "lines": lines, "lineCount": len(lines),
            "fuelTotal": f"{fuel_total:.2f}", "surcharge": sur, "odo": odo, "staffName": staff,
            "notes": notes, "submittedAt": sub_at, "source": "silkwood_dashboard", "backupSheet": False,
            "tillLookup": True}
    url = os.environ.get("FLEET_CARD_WEBHOOK_URL", "").strip(); key = os.environ.get("FLEET_CARD_WEBHOOK_KEY", "").strip()
    preview = {"salesNumber": sales, "card": "•••• " + last4, "cardExpiry": exp, "fuelProduct": prod, "fuelLitres": litres,
               "fuelAmount": amount, "lines": lines, "fuelTotal": body["fuelTotal"], "surcharge": sur, "odo": odo, "staffName": staff,
               "tillLookup": True, "configured": bool(url and key)}
    if b.get("dryRun") is True: return 200, {"ok": True, "dryRun": True, "preview": preview}
    if re.fullmatch(r"(?i)test\d*", sales):  # staff test: full validation, never posted to the webhook, not used for duplicate-blocking
        c = None
        try:
            c = db()
            c.execute("INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)",
                (today(), now().strftime("%Y-%m-%d %H:%M:%S"), staff, "fleet_card-test", json.dumps({"status": "test - not sent", "sales": sales, "last4": last4, "lines": lines})))
            c.commit()
        except Exception: pass
        finally:
            if c is not None: c.close()
        return 200, {"ok": True, "test": True, "status": "test - not sent", "last4": last4}
    if not url or not key: return 503, {"error": "Fleet Card Pay is not configured on the server"}
    c = db()
    try:
        dup = any(json.loads(r["detail"] or "{}").get("sales") == sales and json.loads(r["detail"] or "{}").get("last4") == last4
                  and str(json.loads(r["detail"] or "{}").get("status", "")).startswith("sent")
                  for r in c.execute("SELECT detail FROM audit WHERE action='fleet_card' AND at>=?", ((now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),)))
    except Exception: dup = False
    finally: c.close()
    if dup and b.get("confirmDuplicate") is not True:
        return 409, {"error": f"Sale {sales} on card ending {last4} was already sent this week. Do not send it twice.", "duplicate": True}
    hd = {"Content-Type": "application/json", "User-Agent": "silkwood-dashboard", "Authorization": "Bearer " + key}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), hd, method="POST"), timeout=30) as r:
            st = f"sent {r.status}"; ok = 200 <= r.status < 300
    except urllib.error.HTTPError as e: st, ok = f"failed HTTP {e.code}", False
    except Exception as e: st, ok = f"failed {type(e).__name__}", False
    c = None
    try:
        c = db()
        c.execute("INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)",
            (today(), now().strftime("%Y-%m-%d %H:%M:%S"), staff, "fleet_card", json.dumps({"status": st, "sales": sales, "last4": last4, "lines": lines})))
        c.commit()
    except Exception: pass
    finally:
        if c is not None: c.close()
    return (200, {"ok": True, "status": st, "last4": last4}) if ok else (502, {"error": "Not sent (" + st + "). Nothing was lodged. Try again."})

def to_cents(price):
    return int((Decimal(str(price)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def money(cents):
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"

def menu_items():
    """id -> {name, cents} from static/order/menu.json. Client prices are never used."""
    global _menu_cache
    if _menu_cache is not None:
        return _menu_cache
    with _menu_lock:
        if _menu_cache is None:
            data = json.loads((ROOT / "static" / "order" / "menu.json").read_text())
            items = {}
            for cat in data.get("categories") or []:
                for it in cat.get("items") or []:
                    items[int(it["id"])] = {"name": str(it["name"]), "cents": to_cents(it["price"])}
            _menu_cache = items
    return _menu_cache

def order_warn(msg):
    """Warnings only. Never include ORDER_WEBHOOK_KEY (or any other secret) in msg."""
    print(msg, file=sys.stderr, flush=True)

def client_ip(handler):
    """Last X-Forwarded-For hop (the address the platform appended), else the socket address."""
    parts = [p.strip() for p in (handler.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
    ip = parts[-1] if parts else (handler.client_address[0] if handler.client_address else "")
    return (ip or "unknown")[:64]

def order_rate_ok(ip):
    now_ts = time.time()
    with _order_lock:
        hits = [t for t in _order_hits.get(ip, []) if now_ts - t < ORDER_RATE_WINDOW]
        if len(hits) >= ORDER_RATE_MAX:
            _order_hits[ip] = hits
            return False
        hits.append(now_ts)
        _order_hits[ip] = hits
        if len(_order_hits) > 4000:
            cutoff = now_ts - ORDER_RATE_WINDOW
            for k in list(_order_hits):
                kept = [t for t in _order_hits[k] if t >= cutoff]
                if kept:
                    _order_hits[k] = kept
                else:
                    del _order_hits[k]
        return True

def honeypot_tripped(b):
    hp = b.get("company_website", "") if isinstance(b, dict) else ""
    if hp is None or hp == "":
        return False
    if not isinstance(hp, str):
        return True
    return bool(hp.strip())

def parse_mobile(s):
    """Australian mobile -> 04xxxxxxxx. Spaces and punctuation are ignored. Landlines are rejected."""
    raw = str(s or "").strip()
    plus = raw.startswith("+")
    raw = re.sub(r"\D", "", raw)
    if plus or raw.startswith("61"):
        if raw.startswith("61"):
            raw = raw[2:]
    if raw and not raw.startswith("0"):
        raw = "0" + raw
    if re.fullmatch(r"04\d{8}", raw):
        return raw
    return None

def _plain(v, limit):
    """Single-line customer text. Returns (text, error). error is 'type' or 'long'."""
    if v is None:
        return "", None
    if not isinstance(v, str):
        return None, "type"
    s = v.replace("\r", " ").replace("\n", " ")
    s = re.sub(r"[\x00-\x1f\x7f]", "", s)
    s = re.sub(r" +", " ", s).strip()
    if len(s) > limit:
        return None, "long"
    return s, None

def _block(v, limit):
    if v is None:
        return "", None
    if not isinstance(v, str):
        return None, "type"
    s = v.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s).strip()
    if len(s) > limit:
        return None, "long"
    return s, None

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,80}\.[A-Za-z]{2,24}$")

def parse_pickup(date_s, time_s, when):
    """A 15-minute Brisbane slot from 10:30 to 19:15, at least 20 minutes away, within 7 days."""
    if not isinstance(date_s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_s):
        return None, "Choose a pickup date."
    if not isinstance(time_s, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time_s):
        return None, "Choose a pickup time."
    try:
        day = date.fromisoformat(date_s)
    except ValueError:
        return None, "Choose a pickup date."
    today_d = when.date()
    if day < today_d or day > today_d + timedelta(days=ORDER_DAYS):
        return None, "Pickup can be today or up to 7 days ahead."
    hh, mm = int(time_s[:2]), int(time_s[3:])
    minutes = hh * 60 + mm
    if mm % 15 != 0 or minutes < ORDER_OPEN or minutes > ORDER_CLOSE:
        return None, "Pickup times run from 10:30 to 19:15, every 15 minutes."
    slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)
    if slot < when + ORDER_LEAD:
        return None, "Choose a pickup time at least 20 minutes from now."
    return slot, None

def _parse_id(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\d{1,12}", v):
        return int(v)
    return None

def _parse_qty(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\d{1,4}", v):
        return int(v)
    return None

def build_order(b, when):
    """Validate and price an order. Returns (status, payload_or_error). Prices come only from the menu."""
    if not isinstance(b, dict):
        return 400, {"error": "Could not read that order."}
    kind = b.get("type")
    if kind not in ORDER_QTY_CAP:
        return 400, {"error": "Choose takeaway pickup or catering."}
    cap = ORDER_QTY_CAP[kind]
    raw_items = b.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return 400, {"error": "Add at least one item."}
    if len(raw_items) > len(menu_items()):
        return 400, {"error": "That order has too many lines."}
    catalogue = menu_items()
    lines, seen, total = [], set(), 0
    for raw in raw_items:
        if not isinstance(raw, dict):
            return 400, {"error": "That order has a line we could not read."}
        iid = _parse_id(raw.get("id"))
        if iid is None or iid not in catalogue:
            return 400, {"error": "That item is not on the menu."}
        if iid in seen:
            return 400, {"error": "Each item can only be listed once."}
        seen.add(iid)
        qty = _parse_qty(raw.get("qty"))
        if qty is None or qty < 1:
            return 400, {"error": "Enter a quantity for each item."}
        if qty > cap:
            label = "Takeaway" if kind == "takeaway" else "Catering"
            return 400, {"error": f"{label} orders can include up to {cap} of each item."}
        note, nerr = _plain(raw.get("notes", raw.get("note")), ORDER_ITEM_NOTE_MAX)
        if nerr == "type":
            return 400, {"error": "Item notes must be text."}
        if nerr == "long":
            return 400, {"error": f"Item notes must be {ORDER_ITEM_NOTE_MAX} characters or fewer."}
        item = catalogue[iid]
        line_cents = item["cents"] * qty
        total += line_cents
        lines.append({"id": iid, "name": item["name"], "qty": qty, "unit": money(item["cents"]), "line": money(line_cents), "notes": note})
    cust = b.get("customer")
    if not isinstance(cust, dict):
        return 400, {"error": "Enter your name and mobile."}
    name, err = _plain(cust.get("name"), ORDER_NAME_MAX)
    if err == "long":
        return 400, {"error": f"Name must be {ORDER_NAME_MAX} characters or fewer."}
    if err or not name:
        return 400, {"error": "Enter your name."}
    mobile = parse_mobile(cust.get("mobile"))
    if not mobile:
        return 400, {"error": "Enter an Australian mobile number, like 0412 345 678."}
    email, err = _plain(cust.get("email"), ORDER_EMAIL_MAX)
    if err == "type":
        return 400, {"error": "Email must be text."}
    if err == "long":
        return 400, {"error": "Email is too long."}
    if email and not _EMAIL_RE.fullmatch(email):
        return 400, {"error": "Enter a valid email, or leave it blank."}
    slot, err = parse_pickup(b.get("pickup_date"), b.get("pickup_time"), when)
    if err:
        return 400, {"error": err}
    notes, err = _block(b.get("notes"), ORDER_NOTE_MAX)
    if err == "type":
        return 400, {"error": "Order notes must be text."}
    if err == "long":
        return 400, {"error": f"Order notes must be {ORDER_NOTE_MAX} characters or fewer."}
    payload = {
        "type": kind,
        "customer": {"name": name, "mobile": mobile, "email": email},
        "pickup": slot.isoformat(timespec="seconds"),
        "items": lines,
        "total": money(total),
        "notes": notes,
        "created_at": when.isoformat(timespec="seconds"),
    }
    return 200, payload

def _unique_violation(exc):
    s = (type(exc).__name__ + " " + str(exc)).lower()
    return "unique" in s or "duplicate" in s

def next_order_id(c, when):
    prefix = "SW-" + when.strftime("%m%d") + "-"
    row = c.execute("SELECT id FROM orders WHERE id LIKE ? ORDER BY id DESC LIMIT 1", (prefix + "%",)).fetchone()
    n = 1
    if row:
        tail = str(row["id"])[len(prefix):]
        if tail.isdigit():
            n = int(tail) + 1
    if n > 999:
        raise RuntimeError("order id space full")
    return f"{prefix}{n:03d}"

def insert_order(payload, ip):
    last = None
    for _ in range(6):
        c = db()
        try:
            when = datetime.fromisoformat(payload["created_at"])
            oid = next_order_id(c, when)
            stored = {"id": oid, **payload}
            c.execute("INSERT INTO orders(id,created_at,payload,webhook_status,ip) VALUES(?,?,?,?,?)",
                      (oid, stored["created_at"], json.dumps(stored, ensure_ascii=False), "pending", (ip or "")[:64]))
            c.commit()
            return stored, None
        except RuntimeError as e:
            return None, e
        except Exception as e:
            last = e
            if not _unique_violation(e):
                return None, e
        finally:
            c.close()
    return None, last

def forward_order(payload):
    """POST the order JSON to ORDER_WEBHOOK_URL. Missing config or a failed call is a warning, not a customer error.
    The bearer key is read from ORDER_WEBHOOK_KEY and is never logged."""
    import urllib.request, urllib.error
    url = os.environ.get("ORDER_WEBHOOK_URL", "").strip()
    key = os.environ.get("ORDER_WEBHOOK_KEY", "").strip()
    if not url or not key:
        order_warn("order webhook: not configured; order saved")
        return "skipped"
    data = json.dumps(payload, ensure_ascii=False).encode()
    hd = {"Content-Type": "application/json", "User-Agent": "silkwood-order", "Authorization": "Bearer " + key}
    try:
        req = urllib.request.Request(url, data, hd, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            st = f"sent {r.status}" if 200 <= r.status < 300 else f"failed HTTP {r.status}"
    except urllib.error.HTTPError as e:
        st = f"failed HTTP {e.code}"
    except Exception as e:
        st = f"failed {type(e).__name__}"
    if not st.startswith("sent"):
        order_warn("order webhook: " + st)
    return st

def place_order(b, ip, when=None):
    when = when or now()
    when = when.replace(tzinfo=TZ) if when.tzinfo is None else when.astimezone(TZ)
    if honeypot_tripped(b):
        return 400, {"error": "Could not place this order."}
    code, result = build_order(b, when)
    if code != 200:
        return code, result
    stored, err = insert_order(result, ip)
    if isinstance(err, RuntimeError):
        order_warn("order save failed: id space full")
        return 503, {"error": "The shop is not taking more online orders today. Please call (07) 4065 2263."}
    if err is not None or stored is None:
        order_warn("order save failed: " + (type(err).__name__ if err else "unknown"))
        return 500, {"error": "Could not save your order. Please call the shop on (07) 4065 2263."}
    status = forward_order(stored)
    c = None
    try:
        c = db()
        c.execute("UPDATE orders SET webhook_status=? WHERE id=?", (status[:80], stored["id"]))
        c.commit()
    except Exception:
        order_warn("order webhook status not saved")
    finally:
        if c is not None: c.close()
    return 200, {
        "ok": True,
        "id": stored["id"],
        "type": stored["type"],
        "pickup": stored["pickup"],
        "total": stored["total"],
        "payment": "Pay when you collect",
        "items": [{"name": it["name"], "qty": it["qty"], "line": it["line"], "notes": it["notes"]} for it in stored["items"]],
    }

_HISTORY_SUBS = ("id", "area", "staff", "at", "email_status", "email_error", "webhook_status")

def _history_dates(c):
    return sorted({list(dict(r).values())[0] for r in c.execute("SELECT date FROM logs UNION SELECT date FROM task_done UNION SELECT date FROM days UNION SELECT date FROM audit UNION SELECT date FROM shifts")}, reverse=True)[:60]

def _tasks_for_loaded(tasks, done_on, d, today_d, ever_done):
    """Same day list as tasks_for, from rows already loaded for every date in the report."""
    wd = date.fromisoformat(d).weekday()
    out = []
    for t in tasks:
        if t["start_date"] is None or t["start_date"] > d: continue
        if t["repeat"] == "weekly" and t["weekday"] != wd: continue
        if t["repeat"] == "once" and t["start_date"] != d:
            if d != today_d: continue
            if t["id"] in ever_done: continue
        seen = dict(t)
        seen["done"] = done_on.get(t["id"])
        out.append(seen)
    return out

def _by_date(rows, key="date"):
    out = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out

def history_payload():
    """Reports list for up to 60 dates. One connection, one query per table.

    Neon is cross-region, so a per-day day_state() was hundreds of round trips (~20s).
    The read stays on a single checkout so a failure still returns the connection.
    """
    c = db()
    try:
        dates = _history_dates(c)
        if not dates: return []
        ph = ",".join("?" for _ in dates)
        args = tuple(dates)
        items = [dict(r) for r in c.execute("SELECT * FROM items WHERE active=1 ORDER BY kind, sort, id")]
        tasks = [dict(t) for t in c.execute("SELECT * FROM tasks WHERE active=1")]
        done_on = {}
        names = {}
        def add_name(day, staff):
            if staff: names.setdefault(day, set()).add(staff)
        for r in c.execute(f"SELECT task_id, date, staff, at FROM task_done WHERE date IN ({ph})", args):
            done_on.setdefault(r["date"], {})[r["task_id"]] = dict(staff=r["staff"], at=r["at"])
            add_name(r["date"], r["staff"])
        logs = {}
        for r in c.execute(f"SELECT date, kind, ref, data, bad, staff FROM logs WHERE date IN ({ph}) ORDER BY at", args):
            logs.setdefault(r["date"], []).append({"kind": r["kind"], "ref": r["ref"], "bad": r["bad"], "data": json.loads(r["data"])})
            add_name(r["date"], r["staff"])
        locks = {r["date"]: dict(r) for r in c.execute(f"SELECT * FROM days WHERE date IN ({ph})", args)}
        shifts = _by_date(dict(r) for r in c.execute(f"SELECT * FROM shifts WHERE date IN ({ph}) ORDER BY start_at", args))
        for r in c.execute(f"SELECT date, staff FROM audit WHERE date IN ({ph})", args):
            add_name(r["date"], r["staff"])
        subs = {}
        for r in c.execute(f"SELECT id, date, area, staff, at, email_status, email_error, webhook_status FROM submissions WHERE date IN ({ph}) ORDER BY id", args):
            subs.setdefault(r["date"], []).append({k: r[k] for k in _HISTORY_SUBS})
        today_d = today()
        ever_done = set()
        if today_d in dates:
            ever_done = {r["task_id"] for r in c.execute("SELECT DISTINCT task_id FROM task_done td JOIN tasks t ON t.id=td.task_id WHERE t.repeat='once' AND t.active=1")}
        out = []
        for d in dates:
            day_logs = logs.get(d, [])
            day_tasks = _tasks_for_loaded(tasks, done_on.get(d, {}), d, today_d, ever_done)
            out.append({"date": d, "locked": locks.get(d), "summary": summarise(items, day_logs, day_tasks),
                        "logs": len(day_logs), "staff": sorted(names.get(d, ())), "shifts": shifts.get(d, []),
                        "submissions": subs.get(d, [])})
        return out
    finally:
        c.close()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _security_headers(self, camera=False):
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        # camera=(self) only on the stock page. Every other response keeps the camera off.
        camera_policy = "camera=(self)" if camera else "camera=()"
        self.send_header("Permissions-Policy", camera_policy + ", microphone=(), geolocation=(), payment=()")
        self.send_header("X-Permitted-Cross-Domain-Policies", "none")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
    def send(self, code, obj, ctype="application/json", cache=None, extra=None, camera=False):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", cache or "no-store")
        self._security_headers(camera=camera)
        for k, v in extra or []:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def redirect(self, location, extra=None):
        path = location.split("?", 1)[0]
        if path not in portal.REDIRECT_OK:
            location = "/portal"
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for k, v in extra or []:
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")
    def do_GET(self):
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if portal.wants(u.path):
            return portal.handle_get(self, u)
        if u.path in ("/", "/index.html"):
            return self.send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if u.path == "/healthz":
            threading.Thread(target=maybe_auto_final, name="auto-final-kick", daemon=True).start()
            return self.send(200, {"ok": True})
        if u.path in ("/order", "/order/"):  # public customer page; no staff PIN and no dashboard data
            return self.send(200, (ROOT / "static" / "order" / "index.html").read_bytes(), "text/html; charset=utf-8")
        m = re.fullmatch(r"/static/order/(menu\.json|img/[A-Za-z0-9._-]+\.webp)", u.path)
        if m:
            rel = m.group(1)
            base = (ROOT / "static" / "order").resolve()
            fp = (base / rel).resolve()
            try:
                fp.relative_to(base)
            except ValueError:
                return self.send(404, {"error": "not found"})
            if not fp.is_file():
                return self.send(404, {"error": "not found"})
            if rel.endswith(".json"):
                return self.send(200, fp.read_bytes(), "application/json", cache="public, max-age=60")
            return self.send(200, fp.read_bytes(), "image/webp", cache="public, max-age=86400")
        if u.path == "/api/staff": return self.send(200, {"staff": known_staff()})
        m = re.fullmatch(r"/p/([A-Za-z0-9_-]{32})\.jpg", u.path)
        if m:  # unguessable capability link (192-bit random id) so the webhook / routines can fetch it
            c = db()
            try: r = c.execute("SELECT data FROM closing_photos WHERE id=?", (m.group(1),)).fetchone()
            finally: c.close()
            if not r: return self.send(404, {"error": "not found"})
            self.send_response(200); self.send_header("Content-Type", "image/jpeg"); self.send_header("Content-Length", str(len(bytes(r["data"]))))
            self.send_header("Cache-Control", "private, max-age=86400"); self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'"); self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Robots-Tag", "noindex"); self.end_headers(); self.wfile.write(bytes(r["data"])); return
        if u.path == "/sw.js":  # served from root so its scope covers the whole app
            return self.send(200, (ROOT / "static" / "sw.js").read_bytes(), "text/javascript; charset=utf-8")
        m = re.fullmatch(r"/static/([a-z0-9-]+\.(png|webmanifest|js|css|woff2))", u.path)
        if m and (ROOT / "static" / m.group(1)).is_file():
            ct = {"png": "image/png", "webmanifest": "application/manifest+json", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "woff2": "font/woff2"}[m.group(2)]
            cache = "public, max-age=604800" if m.group(2) == "woff2" else None
            return self.send(200, (ROOT / "static" / m.group(1)).read_bytes(), ct, cache=cache)
        if u.path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            return self.send(200, (ROOT / "static" / ("icon-192.png" if u.path == "/favicon.ico" else "apple-touch-icon.png")).read_bytes(), "image/png")
        if not self.authed(): return self.send(401, {"error": "staff PIN required", "pin": True})
        m = re.fullmatch(r"/submission/(\d+)", u.path)
        if m:
            c = db()
            try: r = c.execute("SELECT * FROM submissions WHERE id=?", (int(m.group(1)),)).fetchone()
            finally: c.close()
            if not r: return self.send(404, {"error": "not found"})
            r = dict(r); return self.send(200, snapshot_html(r, json.loads(r["snapshot"]), True).encode(), "text/html; charset=utf-8")
        if u.path == "/api/test-email":  # manager only; sends synchronously and reports the result
            if q.get("pin") != MANAGER_PIN: return self.send(403, {"error": "wrong PIN"})
            who = (q.get("staff") or "manager")[:40]
            st, info = send_email(None, f"TEST – Silkwood dashboard email check – {now():%Y-%m-%d %H:%M}",
                f'<div style="font-family:system-ui;padding:16px"><h2 style="color:#C62828">TEST email</h2><p>Sent from the Silkwood dashboard by {H_.escape(who)} at {now():%Y-%m-%d %H:%M} (Brisbane). Daily submissions will arrive like this.</p></div>')
            return self.send(200, {"status": st, "info": info})
        if u.path == "/api/test-webhook":  # manager only; sends a clearly-marked TEST payload synchronously
            if q.get("pin") != MANAGER_PIN: return self.send(403, {"error": "wrong PIN"})
            t = now().strftime("%Y-%m-%d %H:%M:%S")
            st = post_webhook(None, {"TEST": True, "note": "TEST payload from the Silkwood dashboard — not a real submission",
                "date": t[:10], "area": "kitchen", "submitted_by": "TEST", "submitted_at": t,
                "alerts": ["TEST Kitchen Freezer 1: -10.0°C"], "not_logged": ["TEST Walk-In Cool Room"],
                "temperatures": [{"unit": "TEST Kitchen Freezer 1", "temp": -10.0, "ok": False, "at": t[11:16], "staff": "TEST"}],
                "jobs_done": [{"title": "TEST Wipe benches", "done": True, "by": "TEST", "at": t[11:16]}],
                "jobs_not_done": [{"title": "TEST Clean fryer oil", "done": False}],
                "prep": [{"item": "TEST Chips", "qty": "2", "staff": "TEST"}], "hotbox_rotation": [{"box": "TEST Hot Box", "item": "Pies", "qty": "6", "time": t[11:16]}],
                "fuel": [], "shifts": [{"staff": "TEST", "area": "kitchen", "start_at": t[:11] + "06:00:00", "end_at": t, "hours": 1.0}]})
            return self.send(200, {"status": st})
        if u.path == "/api/pincheck":  # manager PIN check (read-only)
            return self.send(200 if q.get("pin") == MANAGER_PIN else 403, {"ok": q.get("pin") == MANAGER_PIN})
        if u.path == "/api/day":
            d = q.get("date") or today()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d): return self.send(400, {"error": "bad date"})
            return self.send(200, day_state(d))
        if u.path == "/api/kitchen-shift":
            return self.send(*kitchen_shifts.get_checklist(q.get("date") or today(), q.get("shift") or ""))
        if u.path == "/api/history":
            return self.send(200, history_payload())
        self.send(404, {"error": "not found"})
    def authed(self):
        return not STAFF_PIN or self.headers.get("X-Staff-Pin", "") == STAFF_PIN
    def public_order(self):
        """POST /api/order. Public. Never reads staff tables and never returns dashboard state."""
        ip = client_ip(self)
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            n = 0
        elif not re.fullmatch(r"\d{1,8}", raw_len.strip()):
            return self.send(400, {"error": "Bad request."})
        else:
            n = int(raw_len)
        if n > ORDER_MAX_BODY:
            self.close_connection = True
            return self.send(413, {"error": "That order is too large."})
        if not order_rate_ok(ip):
            if n:
                self.rfile.read(n)
            return self.send(429, {"error": "Too many orders from this network. Please wait a few minutes and try again."})
        try:
            raw = self.rfile.read(n) if n else b""
            b = json.loads(raw or b"{}")
        except Exception:
            return self.send(400, {"error": "Could not read that order."})
        try:
            code, res = place_order(b, ip)
        except Exception as e:
            order_warn("order failed: " + type(e).__name__)
            return self.send(500, {"error": "Could not place your order. Please call the shop on (07) 4065 2263."})
        return self.send(code, res)
    def do_POST(self):
        if portal.wants(urlparse(self.path).path):
            return portal.handle_post(self)
        if urlparse(self.path).path == "/api/order":
            return self.public_order()
        if not self.authed(): return self.send(401, {"error": "staff PIN required", "pin": True})
        if urlparse(self.path).path == "/api/closing/photo":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_200_000: return self.send(413, {"error": "photo too large (max 1.5 MB)"})
            try: b = self.body()
            except Exception: return self.send(400, {"error": "bad json"})
            if not isinstance(b, dict): return self.send(400, {"error": "bad json"})
            return self.send(*photo_upload(b))
        if urlparse(self.path).path == "/api/fleet":
            try: b = self.body()
            except Exception: return self.send(400, {"error": "bad json"})
            if not isinstance(b, dict): return self.send(400, {"error": "bad json"})
            return self.send(*fleet_submit(b))
        if urlparse(self.path).path == "/api/kitchen":
            try: b = self.body()
            except Exception: return self.send(400, {"error": "bad json"})
            if not isinstance(b, dict): return self.send(400, {"error": "bad json"})
            return self.send(*kitchen_submit(b))
        if urlparse(self.path).path == "/api/kitchen-shift":
            try: b = self.body()
            except Exception: return self.send(400, {"error": "bad json"})
            if not isinstance(b, dict): return self.send(400, {"error": "bad json"})
            return self.send(*kitchen_shifts.submit_checklist(b))
        if urlparse(self.path).path == "/api/closing":
            try: b = self.body()
            except Exception: return self.send(400, {"error": "bad json"})
            if not isinstance(b, dict): return self.send(400, {"error": "bad json"})
            code, res = closing_submit(b)
            if code == 200 and b.get("test") is not True:  # closing done -> send the WHOLE day's log as the final submit
                res["final_log"] = final_day_log(str(b.get("checklistDate")), str(res.get("staff") or b.get("staffName") or "").strip()[:40])
            return self.send(code, res)
        self.handle_write("POST")
    def do_DELETE(self):
        if not self.authed(): return self.send(401, {"error": "staff PIN required", "pin": True})
        self.handle_write("DELETE")
    def handle_write(self, m):
        try: b = self.body()
        except Exception: return self.send(400, {"error": "bad json"})
        p = urlparse(self.path).path
        c = db(); after = []
        try:
            ts = now().strftime("%Y-%m-%d %H:%M:%S")
            d = b.get("date") or today()
            def locked(): return c.execute("SELECT 1 FROM days WHERE date=?", (d,)).fetchone()
            staff = (b.get("staff") or "").strip()[:40]
            if not staff:  # every write must carry the staff member's name
                return self.send(400, {"error": "staff name required", "name": True})
            if p in ("/api/tick", "/api/log", "/api/submit", "/api/log/delete", "/api/food", "/api/food/delete",
                     "/api/hotbox", "/api/hotbox/out", "/api/hotbox/delete", "/api/discard", "/api/discard/delete",
                     "/api/cold", "/api/cold/out", "/api/cold/delete") and locked():
                return self.send(409, {"error": f"{d} is submitted and locked"})
            if p == "/api/task":
                if b.get("delete"): c.execute("UPDATE tasks SET active=0 WHERE id=?", (b["id"],))
                else:
                    title = (b.get("title") or "").strip()[:120]
                    if not title or b.get("tab") not in ("kitchen", "shop") or b.get("repeat") not in ("once", "daily", "weekly"):
                        return self.send(400, {"error": "title, tab and repeat required"})
                    wd = date.fromisoformat(d).weekday() if b["repeat"] == "weekly" else None
                    if b.get("weekday") not in (None, ""): wd = int(b["weekday"])
                    due = b.get("due_time") or None
                    if b.get("id"):
                        c.execute("UPDATE tasks SET title=?,tab=?,repeat=?,weekday=?,due_time=?,example=0 WHERE id=?", (title, b["tab"], b["repeat"], wd, due, b["id"]))
                    else:
                        c.execute("INSERT INTO tasks(tab,title,repeat,weekday,due_time,start_date,created_by) VALUES(?,?,?,?,?,?,?)", (b["tab"], title, b["repeat"], wd, due, d, staff))
            elif p == "/api/tick":
                if b.get("undo"): c.execute("DELETE FROM task_done WHERE task_id=? AND date=?", (b["id"], d))
                else:
                    if not staff: return self.send(400, {"error": "staff name required"})
                    c.execute("INSERT OR REPLACE INTO task_done VALUES(?,?,?,?)", (b["id"], d, staff, ts))
            elif p == "/api/log":
                if not staff: return self.send(400, {"error": "staff name required"})
                kind = b.get("kind"); data = b.get("data") or {}
                if kind not in ("ktemp", "stemp", "prep", "hotbox", "fuel", "tomorrow"): return self.send(400, {"error": "bad kind"})
                bad = 0
                if kind in ("ktemp", "stemp"):
                    it = c.execute("SELECT * FROM items WHERE id=?", (b.get("ref"),)).fetchone()
                    if not it: return self.send(400, {"error": "unknown unit"})
                    try: data["temp"] = float(data.get("temp"))
                    except Exception: return self.send(400, {"error": "temperature required"})
                    data["name"], data["type"] = it["name"], it["type"]; bad = is_bad(it["type"], data["temp"])
                if kind == "fuel":
                    data = {"water": "yes" if data.get("water") == "yes" else "no", "water_mm": data.get("water_mm") or 0,
                            **({"fuel_l": str(data["fuel_l"])[:12]} if data.get("fuel_l") not in (None, "") else {}),
                            **({"notes": str(data["notes"])[:200]} if (data.get("notes") or "").strip() else {})}
                if b.get("log_id"):
                    c.execute("UPDATE logs SET data=?,staff=?,at=?,bad=? WHERE id=? AND date=?", (json.dumps(data), staff, ts, bad, b["log_id"], d))
                else:
                    c.execute("INSERT INTO logs(date,kind,ref,data,staff,at,bad) VALUES(?,?,?,?,?,?,?)", (d, kind, str(b.get("ref") or ""), json.dumps(data), staff, ts, bad))
            elif p == "/api/log/delete":
                c.execute("DELETE FROM logs WHERE id=? AND date=?", (b["id"], d))
            elif p == "/api/food":
                stage = b.get("stage"); food = (b.get("food") or "").strip()[:60]
                if stage not in FOOD_STAGES or not food: return self.send(400, {"error": "food and stage required"})
                try: t = float(b.get("temp"))
                except Exception: return self.send(400, {"error": "temperature required"})
                c.execute("INSERT INTO food_temps(date,food,stage,temp,bad,action,staff,at) VALUES(?,?,?,?,?,?,?,?)",
                          (d, food, stage, t, is_bad(FOOD_STAGES[stage][1], t), (b.get("action") or "")[:120] or None, staff, ts))
            elif p == "/api/hotbox":
                item = (b.get("item") or "").strip()[:60]
                if not item: return self.send(400, {"error": "item required"})
                tin = b.get("time_in") or ts[11:16]
                if not re.fullmatch(r"\d{2}:\d{2}", tin): return self.send(400, {"error": "time must be HH:MM"})
                c.execute("INSERT INTO hotbox_items(date,box,item,qty,time_in,staff,at) VALUES(?,?,?,?,?,?,?)",
                          (d, (b.get("box") or "")[:60], item, str(b.get("qty") or "")[:12], f"{d} {tin}:00", staff, ts))
            elif p == "/api/hotbox/out":
                x = c.execute("SELECT * FROM hotbox_items WHERE id=? AND out_at IS NULL", (b.get("id"),)).fetchone()
                if not x: return self.send(404, {"error": "not in hot box"})
                oc = "discarded" if b.get("outcome") == "discarded" else "sold"
                c.execute("UPDATE hotbox_items SET out_at=?, out_by=?, outcome=? WHERE id=?", (ts, staff, oc, x["id"]))
                if oc == "discarded":
                    c.execute("INSERT INTO discards(date,item,qty,reason,hotbox_id,staff,at) VALUES(?,?,?,?,?,?,?)",
                              (today(), x["item"], x["qty"], (b.get("reason") or "Hot box time expired")[:120], x["id"], staff, ts))
            elif p == "/api/discard":
                item = (b.get("item") or "").strip()[:60]
                if not item: return self.send(400, {"error": "item required"})
                c.execute("INSERT INTO discards(date,item,qty,reason,staff,at) VALUES(?,?,?,?,?,?)",
                          (d, item, str(b.get("qty") or "")[:12], (b.get("reason") or "")[:120], staff, ts))
            elif p == "/api/cold":
                err = add_cold_item(c, d, staff, ts, b)
                if err: return self.send(400, {"error": err})
            elif p == "/api/cold/out":
                x = c.execute("SELECT * FROM cold_items WHERE id=? AND out_at IS NULL", (b.get("id"),)).fetchone()
                if not x: return self.send(404, {"error": "not in cold holding"})
                oc = "discarded" if b.get("outcome") == "discarded" else "sold"
                c.execute("UPDATE cold_items SET out_at=?, out_by=?, outcome=? WHERE id=?", (ts, staff, oc, x["id"]))
                if oc == "discarded":
                    c.execute("INSERT INTO discards(date,item,qty,reason,staff,at) VALUES(?,?,?,?,?,?)",
                              (today(), x["item"], x["qty"], "Discarded from cold holding", staff, ts))
            elif p in ("/api/food/delete", "/api/hotbox/delete", "/api/discard/delete", "/api/cold/delete"):
                tbl = {"food": "food_temps", "hotbox": "hotbox_items", "discard": "discards", "cold": "cold_items"}[p.split("/")[2]]
                c.execute(f"DELETE FROM {tbl} WHERE id=? AND date=?", (b.get("id"), d))
            elif p == "/api/item":
                if b.get("delete"): c.execute("UPDATE items SET active=0 WHERE id=?", (b["id"],))
                elif b.get("id"): c.execute("UPDATE items SET name=?,type=COALESCE(?,type),example=0 WHERE id=?", (b["name"].strip()[:60], b.get("type"), b["id"]))
                else:
                    kind = b.get("kind"); typ = b.get("type") or {"fridge": "fridge", "freezer": "freezer"}.get(kind, "")
                    if kind not in ("fridge", "freezer", "kcheck", "prep", "hotbox", "cold") or not (b.get("name") or "").strip(): return self.send(400, {"error": "kind and name required"})
                    c.execute("INSERT INTO items(kind,name,type,sort) VALUES(?,?,?,999)", (kind, b["name"].strip()[:60], typ))
            elif p == "/api/submit":
                if not staff: return self.send(400, {"error": "staff name required"})
                after += day_submit(c, d, staff, b.get("area"), b.get("final") is True)
            elif p == "/api/shift":  # staff start/end shift (server time, Brisbane)
                td = today()
                cur = c.execute("SELECT * FROM shifts WHERE date=? AND staff=? AND end_at IS NULL", (td, staff)).fetchone()
                if b.get("action") == "start":
                    if not cur:  # one open shift per name per day; an open one is resumed
                        area = b.get("area") if b.get("area") in ("kitchen", "shop") else ""
                        c.execute("INSERT INTO shifts(date,staff,area,start_at) VALUES(?,?,?,?)", (td, staff, area, ts))
                elif b.get("action") == "end":
                    if not cur: return self.send(409, {"error": "no open shift"})
                    c.execute("UPDATE shifts SET end_at=?, hours=? WHERE id=?", (ts, shift_hours(cur["start_at"], ts), cur["id"]))
                else: return self.send(400, {"error": "action start or end"})
            elif p in ("/api/shift/fix", "/api/shift/delete"):  # manager only
                if str(b.get("pin")) != MANAGER_PIN: return self.send(403, {"error": "wrong PIN"})
                sh = c.execute("SELECT * FROM shifts WHERE id=?", (b.get("id"),)).fetchone()
                if not sh: return self.send(404, {"error": "no such shift"})
                if p.endswith("delete"): c.execute("DELETE FROM shifts WHERE id=?", (sh["id"],))
                else:
                    def at(hm, old):
                        if not hm: return old
                        if not re.fullmatch(r"\d{2}:\d{2}", hm): raise ValueError("time must be HH:MM")
                        return f'{sh["date"]} {hm}:00'
                    try: st, en = at(b.get("start"), sh["start_at"]), at(b.get("end"), sh["end_at"])
                    except ValueError as e: return self.send(400, {"error": str(e)})
                    if en and en < st: return self.send(400, {"error": "end is before start"})
                    c.execute("UPDATE shifts SET start_at=?, end_at=?, hours=? WHERE id=?", (st, en, shift_hours(st, en) if en else None, sh["id"]))
            elif p == "/api/unlock":  # manager reopen
                if str(b.get("pin")) != MANAGER_PIN: return self.send(403, {"error": "wrong PIN"})
                c.execute("DELETE FROM days WHERE date=?", (d,))
            else: return self.send(404, {"error": "not found"})
            detail = {k: v for k, v in b.items() if k not in ("pin", "staff", "date")}
            c.execute("INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)", (d, ts, staff, p.removeprefix("/api/"), json.dumps(detail)[:500]))
            c.commit()
        finally: c.close()
        # Email and webhook each take a connection. Start them after this one is back in the pool.
        for f in after: f()
        self.send(200, day_state(d))

if __name__ == "__main__":
    init()
    def _smtp_check():  # login-only check at boot (no email sent, no secrets logged)
        h = os.environ.get("SMTP_HOST", "").strip()
        if not h: return print("SMTP check: not configured", flush=True)
        try: print(f"SMTP check: login OK on port {smtp_session(h, int(os.environ.get('SMTP_PORT') or 587), os.environ.get('SMTP_USER', '').strip(), os.environ.get('SMTP_PASS', ''))}", flush=True)
        except Exception as ex: print(f"SMTP check: FAILED {ex}"[:600], flush=True)
    threading.Thread(target=_smtp_check, daemon=True).start()
    start_auto_final()
    print(f"Silkwood dashboard on :{PORT} ({'postgres' if PG else DB}); auto final at 20:30 Australia/Brisbane", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
