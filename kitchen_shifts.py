"""Kitchen Opening / Mid / Closing shift checklists for the staff dashboard.

Additive storage only. Existing tasks, kitchen daily submissions, and till data are left alone.
Prep quantities start from the sample weekday averages in config/kitchen_prep_basis.json.
When the portal kitchen file has daily item sales, day totals for the last 4 of the same
weekday replace the stored day averages. The stored file has no hour-of-day split, so the
afternoon restock figures stay on the sample window averages unless a future kitchen day
row includes per-item hours.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASIS_PATH = ROOT / "config" / "kitchen_prep_basis.json"
SHIFTS = ("opening", "mid", "closing")
SHIFT_DUE = {"opening": "05:00", "mid": "14:00", "closing": "17:30"}
SHIFT_LABEL = {"opening": "Opening", "mid": "Mid", "closing": "Closing"}
SHIFT_FROM = {
    "opening": "From 5:00 AM · prep for the day, setup & checks",
    "mid": "From 2:00 PM · restock for the afternoon & tidy",
    "closing": "From 5:30 PM · prep tomorrow, clean & sign off before leaving",
}
PROMPT = {
    "opening": {
        "title": "Time for opening kitchen work",
        "body": "Prep for today from {weekday} sales, turn on fryers and bain-marie, check temps and dates.",
        "button": "Open opening checklist",
    },
    "mid": {
        "title": "Time for the afternoon (Mid) kitchen check",
        "body": "See what has sold so far, top up for the rest of the day, and do the afternoon tidy.",
        "button": "Open Mid checklist",
    },
    "closing": {
        "title": "Time for closing kitchen work",
        "body": "Prep for tomorrow, clean fryers and hot boxes, check expiry, and sign off before leaving.",
        "button": "Open closing checklist",
    },
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Catalog name fragments → prep keys. Longer names first so bacon egg muffin is not counted as bacon only.
NAME_MAP = (
    ("bacon egg muffin", "bacon"),
    ("bacon egg wrap", "bacon"),
    ("bacon & egg bun", "bacon"),
    ("bacon and egg bun", "bacon"),
    ("chicken cheese crumbed sausage", "crumbed_sausages"),
    ("bacon & cheese crumbed sausage", "crumbed_sausages"),
    ("bacon and cheese crumbed sausage", "crumbed_sausages"),
    ("truckin crumbed sausage", "crumbed_sausages"),
    ("crumbed sausage", "crumbed_sausages"),
    ("small dim sim", "dim_sims"),
    ("potato scallop", "scallops"),
    ("chicken garlic ball", "garlic_balls"),
    ("sweet chilli chicken strip", "strips"),
    ("cheese kabana", "kabana"),
    ("chicken kebab", "kebabs"),
    ("sausage roll", "sausage_rolls"),
    ("wing ding", "wing_dings"),
    ("chicken nugget", "nuggets"),
    ("crumbed fish", "crumbed_fish"),
    ("battered fish", "battered_fish"),
    ("fish hot box", "fish_hot_box"),
    ("trifle", "trifle"),
    ("crunchy drumstick", "crunchy_drumsticks"),
    ("crunchy thigh pc", "crunchy_thighs"),
    ("crunchy wing", "crunchy_wings"),
)

OPENING_TASKS = [
    ("setup", None),
    ("fryers_on", "Turn on fryers and bain-marie"),
    ("wipe_benches", "Wipe down benches and prep area"),
    ("overnight_temps", "Check overnight temps: Kitchen Freezers 1–3 and Walk-In Cool Room"),
    ("check_dates", "Check dates on prepped food; pull anything expired; oldest stock at the front"),
    ("closing_note", "Check yesterday's closing note for anything left to do"),
    ("prep", None),
    ("bacon", "Bacon — cut enough for today's bacon egg muffins, wraps & buns"),
    ("fried_food", "Fried food — top up / defrost"),
    ("kebabs", "Chicken kebabs"),
    ("kabana", "Cut kabana"),
    ("sausage_rolls", "Sausage rolls"),
    ("crunchy", "Top up crunchy chicken buckets (drumsticks, thighs, wings)"),
    ("fish", "Check crumbed fish / defrost fish if needed"),
    ("trifle", "Check trifle — keep stock under 2"),
]
MID_TASKS = [
    ("restock", None),
    ("fried_food", "Fried food — check the hot box, top up what's running low"),
    ("kebabs", "Chicken kebabs"),
    ("kabana", "Cheese kabana"),
    ("sausage_rolls", "Sausage rolls"),
    ("crunchy", "Crunchy chicken buckets"),
    ("dim_sims", "Small dim sims — check the hot box"),
    ("tidy", None),
    ("wipe_benches", "Wipe benches and prep area"),
    ("wipe_crumbs", "Wipe crumbs near fryers"),
    ("fryer_oil", "Check oil in both fryers; clean oil fryer / chicken oil fryer if needed"),
    ("temps_2pm", "2pm temps done"),
    ("short_note", "Note anything short or broken for the closing shift"),
]
CLOSING_TASKS = [
    ("prep", None),
    ("bacon", "Cut bacon for tomorrow"),
    ("fried_food", "Fried food"),
    ("kabana", "Cut kabana"),
    ("kebabs", "Chicken kebabs"),
    ("sausage_rolls", "Sausage rolls"),
    ("crunchy", "Top up chicken buckets"),
    ("fish", "Check crumbed fish / defrost fish if needed"),
    ("trifle", "Check trifle — keep stock under 2"),
    ("clean", None),
    ("oil_fryer", "Clean oil fryer if needed; chicken oil fryer; oil filter cleaned"),
    ("hot_boxes", "Hot boxes: pans, crumbs, interior, glass"),
    ("benches", "Stainless benches wiped; hot plate cleaned and turned off"),
    ("floor", "Floor swept and mopped; bin emptied"),
    ("lockup", "Fryers off; switches off; cool room locked and light off"),
    ("waste", None),
    ("expired", "Expired sandwiches, rolls, wraps & meals discarded and logged in Discards"),
    ("cool_dates", "Cool room and freezers: dates checked, oldest to front"),
    ("weekly", "Weekly: clean inside cool room and kitchen freezers, door seals; behind and under fryers"),
]
TASKS = {"opening": OPENING_TASKS, "mid": MID_TASKS, "closing": CLOSING_TASKS}
TASK_IDS = {shift: [k for k, lab in rows if lab] for shift, rows in TASKS.items()}

_basis_cache = None


def _srv():
    import server
    return server


def load_basis():
    global _basis_cache
    if _basis_cache is None:
        _basis_cache = json.loads(BASIS_PATH.read_text())
    return _basis_cache


def ensure_schema(c):
    c.execute("""
    CREATE TABLE IF NOT EXISTS kitchen_shift_checks(
      date TEXT NOT NULL,
      shift TEXT NOT NULL,
      staff TEXT NOT NULL,
      at TEXT NOT NULL,
      payload TEXT NOT NULL,
      PRIMARY KEY(date, shift)
    )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS ix_kitchen_shift_date ON kitchen_shift_checks(date)")


def _round_qty(v):
    if v is None:
        return None
    n = float(v)
    if n < 0:
        n = 0
    return int(n + 0.5)


def _qty_text(v):
    n = _round_qty(v)
    return "0" if n is None else str(n)


def _norm_name(name):
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def _map_item(name):
    n = _norm_name(name)
    if n == "bacon":
        return None  # extra bacon serves, not a prepared breakfast item
    for frag, key in NAME_MAP:
        if frag in n:
            if key == "crunchy_wings" and ("4 crunchy" in n or "8 crunchy" in n):
                return key
            if key == "crunchy_wings" and n.strip() in ("crunchy wing", "crunchy wings"):
                return key
            if key == "crunchy_wings":
                return None
            return key
    return None


def _parse_packed(packed, catalog):
    items = []
    for part in (packed or "").split(";"):
        if not part:
            continue
        bits = part.split(",")
        try:
            idx = int(bits[0])
        except ValueError:
            continue
        qty = 1.0
        if len(bits) > 1 and bits[1] != "":
            try:
                qty = float(bits[1])
            except ValueError:
                qty = 1.0
        if idx < 0 or idx >= len(catalog):
            continue
        row = catalog[idx]
        name = row[1] if isinstance(row, (list, tuple)) and len(row) > 1 else ""
        items.append((name, qty))
    return items


def _portal_sales(c):
    try:
        row = c.execute("SELECT v FROM portal_meta WHERE k=?", ("sales",)).fetchone()
    except Exception:
        return {}
    if not row:
        return {}
    try:
        data = json.loads(row["v"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def live_day_averages(c, weekday, before_iso):
    """Average daily kitchen item qty for the last 4 matching weekdays before this date."""
    sales = _portal_sales(c)
    kitchen = sales.get("kitchen") if isinstance(sales.get("kitchen"), dict) else {}
    catalog = kitchen.get("catalog") if isinstance(kitchen.get("catalog"), list) else []
    days = kitchen.get("days") if isinstance(kitchen.get("days"), list) else []
    matched = []
    for row in days:
        if not isinstance(row, list) or len(row) < 7:
            continue
        d = str(row[0])
        try:
            wd = date.fromisoformat(d).weekday()
        except ValueError:
            continue
        if wd != weekday or d >= before_iso:
            continue
        matched.append(row)
    matched = matched[-4:]
    if len(matched) < 4:
        return None
    totals = {}
    crunchy = {"crunchy_drumsticks": 0.0, "crunchy_thighs": 0.0, "crunchy_wings": 0.0}
    for row in matched:
        seen = {}
        for name, qty in _parse_packed(row[6], catalog):
            key = _map_item(name)
            if not key:
                continue
            n = _norm_name(name)
            add = qty
            if key == "crunchy_wings" and "4 crunchy" in n:
                add = qty * 4
            elif key == "crunchy_wings" and "8 crunchy" in n:
                add = qty * 8
            seen[key] = seen.get(key, 0.0) + add
        for key, qty in seen.items():
            if key.startswith("crunchy_"):
                crunchy[key] = crunchy.get(key, 0.0) + qty
            else:
                totals[key] = totals.get(key, 0.0) + qty
    n = float(len(matched))
    avg = {k: v / n for k, v in totals.items()}
    crunchy_avg = {k.replace("crunchy_", ""): v / n for k, v in crunchy.items()}
    if not any(crunchy_avg.values()):
        crunchy_avg = None
    return {
        "days": [str(r[0]) for r in matched],
        "count": len(matched),
        "day": avg,
        "crunchy": crunchy_avg,
    }


def _dec_token(tok):
    tok = str(tok or "")
    if tok == "":
        return 1.0
    if tok.startswith("_"):
        try:
            return float(tok[1:])
        except ValueError:
            return None
    sign = 1
    if tok.startswith("-"):
        sign = -1
        tok = tok[1:]
    try:
        return float(sign * int(tok, 36))
    except ValueError:
        return None


def _parse_product_daily(pack):
    out = {}
    for part in (pack or "").split(";"):
        if not part or ":" not in part:
            continue
        idx, rest = part.split(":", 1)
        try:
            day_i = int(idx, 36)
        except ValueError:
            continue
        fields = rest.split(",")
        qty = _dec_token(fields[0] if fields else "")
        if qty is None:
            qty = 1.0
        out[day_i] = qty
    return out


def _product_search(c):
    try:
        row = c.execute("SELECT payload FROM portal_blobs WHERE dataset=?", ("product-search",)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    raw = row["payload"] if hasattr(row, "keys") else row[0]
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def live_product_search_averages(c, weekday, before_iso):
    """Last 4 same-weekday daily qtys from the product-search archive, if kitchen days are missing."""
    data = _product_search(c)
    if not data:
        return None
    dates = data.get("dates") if isinstance(data.get("dates"), list) else []
    products = data.get("products") if isinstance(data.get("products"), list) else []
    matched = []
    for i, raw in enumerate(dates):
        d = str(raw)
        try:
            wd = date.fromisoformat(d).weekday()
        except ValueError:
            continue
        if wd == weekday and d < before_iso:
            matched.append((i, d))
    matched = matched[-4:]
    if len(matched) < 4:
        return None
    totals = {}
    crunchy = {"drumsticks": 0.0, "thighs": 0.0, "wings": 0.0}
    for prod in products:
        if not isinstance(prod, (list, tuple)) or len(prod) < 8:
            continue
        key = _map_item(prod[1])
        if not key:
            continue
        daily = _parse_product_daily(prod[7])
        n = _norm_name(prod[1])
        for day_i, _d in matched:
            qty = float(daily.get(day_i) or 0)
            if key == "crunchy_wings" and "4 crunchy" in n:
                qty *= 4
            elif key == "crunchy_wings" and "8 crunchy" in n:
                qty *= 8
            if key.startswith("crunchy_"):
                crunchy[key.replace("crunchy_", "")] = crunchy.get(key.replace("crunchy_", ""), 0.0) + qty
            else:
                totals[key] = totals.get(key, 0.0) + qty
    n = 4.0
    avg = {k: v / n for k, v in totals.items()}
    crunchy_avg = {k: v / n for k, v in crunchy.items()}
    if not any(crunchy_avg.values()):
        crunchy_avg = None
    if not avg and not crunchy_avg:
        return None
    return {
        "days": [d for _i, d in matched],
        "count": 4,
        "day": avg,
        "crunchy": crunchy_avg,
        "source": "product-search",
    }


def sold_today_items(c, day):
    try:
        row = c.execute("SELECT as_of, top_items FROM portal_sales_today WHERE date=?", (day,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    raw = row["top_items"] if hasattr(row, "keys") else row[1]
    as_of = row["as_of"] if hasattr(row, "keys") else row[0]
    try:
        items = json.loads(raw or "[]")
    except Exception:
        return None
    if not isinstance(items, list):
        return None
    sold = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        key = _map_item(it.get("description") or it.get("name") or "")
        if not key or key.startswith("crunchy_"):
            continue
        try:
            qty = float(it.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        sold[key] = sold.get(key, 0.0) + qty
    return {"as_of": as_of, "sold": sold}


def _stored_weekday(weekday):
    basis = load_basis()
    days = basis.get("weekdays") or {}
    key = str(weekday)
    if key in days:
        return days[key], False
    # Sample only stored Thursday and Friday. Weekdays use Thursday; weekends use Friday.
    fallback = "3" if weekday <= 3 else "4"
    return days[fallback], True


def prep_basis_for(c, day_iso):
    d = date.fromisoformat(day_iso)
    stored, fallback = _stored_weekday(d.weekday())
    items = {k: dict(v) for k, v in (stored.get("items") or {}).items()}
    crunchy = json.loads(json.dumps(stored.get("crunchy") or {}))
    live = live_day_averages(c, d.weekday(), day_iso) or live_product_search_averages(c, d.weekday(), day_iso)
    source = {
        "kind": "sample_weekday_averages",
        "weekday": WEEKDAYS[d.weekday()],
        "fallback_weekday": fallback,
        "live_days": [],
        "note": load_basis().get("note"),
    }
    if live and live["day"]:
        source["kind"] = "dashboard_daily_plus_sample_windows"
        source["live_days"] = live["days"]
        source["fallback_weekday"] = False
        src_name = "product-search archive" if live.get("source") == "product-search" else "kitchen item sales"
        source["note"] = (
            f"Day totals use the dashboard {src_name} for the last 4 {WEEKDAYS[d.weekday()]}s: "
            f"{', '.join(live['days'])}. "
            "Afternoon restock still uses the sample 2 PM-to-close averages, because stored sales have no hour split."
        )
        for key, day_avg in live["day"].items():
            row = items.setdefault(key, {"open": 0, "mid": 0, "b2": 0, "aft": 0, "day": 0})
            stored_day = float(row.get("day") or 0)
            row["day"] = day_avg
            if stored_day > 0:
                scale = day_avg / stored_day
                for field in ("open", "mid", "b2", "aft"):
                    row[field] = float(row.get(field) or 0) * scale
            else:
                row["b2"] = day_avg
        if live.get("crunchy"):
            crunchy["day"] = {k: live["crunchy"].get(k, 0) for k in ("drumsticks", "thighs", "wings")}
    elif fallback:
        source["note"] = (
            f"No last-4 {WEEKDAYS[d.weekday()]} kitchen sales on the dashboard. Using the sample "
            f"{'Thursday' if d.weekday() <= 3 else 'Friday'} window averages as the starting figures."
        )
    elif not live:
        source["note"] = (
            f"No last-4 {WEEKDAYS[d.weekday()]} kitchen sales on the dashboard. "
            f"Using the sample {WEEKDAYS[d.weekday()]} window averages as the starting figures."
        )
    fish_day = sum(float((items.get(k) or {}).get("day") or 0) for k in ("crumbed_fish", "battered_fish", "fish_hot_box"))
    fish_aft = sum(float((items.get(k) or {}).get("aft") or 0) for k in ("crumbed_fish", "battered_fish", "fish_hot_box"))
    return {"items": items, "crunchy": crunchy, "fish_day": fish_day, "fish_aft": fish_aft, "source": source}


def _item(basis, key, field):
    return float(((basis.get("items") or {}).get(key) or {}).get(field) or 0)


def _fried_bits(basis, field):
    parts = [
        ("dim sims", "dim_sims"),
        ("crumbed sausages", "crumbed_sausages"),
        ("scallops", "scallops"),
        ("garlic balls", "garlic_balls"),
        ("chicken strips", "strips"),
        ("wing dings", "wing_dings"),
        ("nuggets", "nuggets"),
    ]
    return ", ".join(f"{label} ~{_qty_text(_item(basis, key, field))}" for label, key in parts)


def _crunchy_bits(basis, field):
    row = ((basis.get("crunchy") or {}).get(field) or {})
    return (
        f"drumsticks ~{_qty_text(row.get('drumsticks'))}, "
        f"thighs ~{_qty_text(row.get('thighs'))}, "
        f"wings ~{_qty_text(row.get('wings'))} pieces"
    )


def _gap_note():
    return "Count what's already prepped and only make the gap."


def checklist_spec(c, day_iso, shift, sold=None):
    d = date.fromisoformat(day_iso)
    weekday = WEEKDAYS[d.weekday()]
    if shift == "opening":
        basis = prep_basis_for(c, day_iso)
        details = {
            "fryers_on": "Existing 6:00 AM dashboard task",
            "wipe_benches": "Existing daily dashboard task",
            "overnight_temps": "Freezers −15°C or colder · Walk-In Cool Room 0–5°C",
            "check_dates": "Daily",
            "closing_note": _yesterday_closing_note(c, day_iso),
            "bacon": f"About {_qty_text(_item(basis, 'bacon', 'day'))} · {weekday} sales. {_gap_note()}",
            "fried_food": f"{_fried_bits(basis, 'day')}. {_gap_note()}",
            "kebabs": f"About {_qty_text(_item(basis, 'kebabs', 'day'))}. {_gap_note()}",
            "kabana": f"About {_qty_text(_item(basis, 'kabana', 'day'))} (cheese kabana). {_gap_note()}",
            "sausage_rolls": f"About {_qty_text(_item(basis, 'sausage_rolls', 'day'))}. {_gap_note()}",
            "crunchy": f"{_crunchy_bits(basis, 'day')}. {_gap_note()}",
            "fish": f"About {_qty_text(basis['fish_day'])} fish items (crumbed, battered, hot box). {_gap_note()}",
            "trifle": f"About {_qty_text(_item(basis, 'trifle', 'day'))}. {_gap_note()}",
        }
        intro = f"Due before the breakfast rush. Mark every task Done or N/A. Prep for today uses {weekday} sales."
        heading = "Opening checklist"
        submit = "Submit opening checklist"
        basis_note = (
            f"Sales basis: {basis['source']['note']} Count what is already prepped and only make the gap."
        )
    elif shift == "mid":
        basis = prep_basis_for(c, day_iso)
        sold_map = (sold or {}).get("sold") or {}
        def sold_line(key, usual_key=None):
            usual = _qty_text(_item(basis, usual_key or key, "aft"))
            if key in sold_map:
                return f"Sold so far today: {_qty_text(sold_map[key])} · usually ~{usual} more after 2 PM. {_gap_note()}"
            return f"Usually after 2 PM: ~{usual}. {_gap_note()}"
        dim_usual = _item(basis, "dim_sims", "b2")
        dim_detail = f"Check the hot box. A normal {weekday} sells about {_qty_text(dim_usual)} by 2 PM."
        if "dim_sims" in sold_map:
            sold_n = sold_map["dim_sims"]
            dim_detail = (
                f"Sold so far today: {_qty_text(sold_n)}. "
                f"A normal {weekday} sells about {_qty_text(dim_usual)} by 2 PM."
            )
            if dim_usual > 0 and sold_n < dim_usual * 0.5:
                dim_detail = (
                    f"Look low: sold so far today {_qty_text(sold_n)} vs ~{_qty_text(dim_usual)} "
                    f"on a normal {weekday} by 2 PM — check if ran out or not scanned."
                )
        details = {
            "fried_food": f"Usually after 2 PM: {_fried_bits(basis, 'aft')}. {_gap_note()}",
            "kebabs": sold_line("kebabs"),
            "kabana": sold_line("kabana"),
            "sausage_rolls": sold_line("sausage_rolls"),
            "crunchy": f"Usually after 2 PM: {_crunchy_bits(basis, 'aft')}. {_gap_note()}",
            "dim_sims": dim_detail,
            "wipe_benches": "Daily",
            "wipe_crumbs": "Daily",
            "fryer_oil": "Daily",
            "temps_2pm": "Dashboard reminder at 2pm",
            "short_note": "For the closing shift",
        }
        intro = "From 2:00 PM, with the 2pm temps. Mark every task Done or N/A."
        heading = "Mid checklist"
        submit = "Submit Mid checklist"
        sold_note = ""
        if sold and sold.get("as_of"):
            sold_note = f" Sold-so-far figures come from today's till upload as of {sold['as_of']}."
        basis_note = (
            f"Sales basis: usual {weekday} sales after 2 PM from {basis['source']['note']}{sold_note} "
            "Count what is already in the hot box and only make the gap."
        )
    else:
        tomorrow = (d + timedelta(days=1)).isoformat()
        basis = prep_basis_for(c, tomorrow)
        t_wd = WEEKDAYS[date.fromisoformat(tomorrow).weekday()]
        details = {
            "bacon": f"About {_qty_text(_item(basis, 'bacon', 'day'))} · normal {t_wd}. {_gap_note()}",
            "fried_food": f"{_fried_bits(basis, 'day')}. {_gap_note()}",
            "kabana": f"About {_qty_text(_item(basis, 'kabana', 'day'))}. {_gap_note()}",
            "kebabs": f"About {_qty_text(_item(basis, 'kebabs', 'day'))}. {_gap_note()}",
            "sausage_rolls": f"About {_qty_text(_item(basis, 'sausage_rolls', 'day'))}. {_gap_note()}",
            "crunchy": f"{_crunchy_bits(basis, 'day')}. {_gap_note()}",
            "fish": f"About {_qty_text(basis['fish_day'])} fish items. {_gap_note()}",
            "trifle": f"About {_qty_text(_item(basis, 'trifle', 'day'))}. {_gap_note()}",
            "oil_fryer": "Daily",
            "hot_boxes": "Daily",
            "benches": "Daily",
            "floor": "Daily",
            "lockup": "Daily",
            "expired": "Daily",
            "cool_dates": "Daily",
            "weekly": "Suggested Monday" if d.weekday() != 0 else "Due today (Monday)",
        }
        intro = f"From 5:30 PM. Finish and sign off before leaving. Prep for tomorrow uses {t_wd} sales."
        heading = "Closing checklist"
        submit = "Submit closing checklist & sign off"
        basis_note = (
            f"Sales basis: tomorrow ({t_wd}) — {basis['source']['note']} "
            "Count what is already prepped and only make the gap."
        )
    sections = []
    current = None
    titles = {
        "setup": "Setup & checks",
        "prep": "Prep for today — have ready (incl. what's already prepped)" if shift == "opening"
        else ("Prep for tomorrow" if shift == "closing" else None),
        "restock": "Restock for the rest of today (2 PM to close)",
        "tidy": "Afternoon tidy",
        "clean": "Closing clean",
        "waste": "Waste, expiry & weekly jobs",
    }
    for key, label in TASKS[shift]:
        if label is None:
            current = {"id": key, "title": titles.get(key) or key, "tasks": []}
            sections.append(current)
            continue
        current["tasks"].append({"id": key, "label": label, "detail": details.get(key) or ""})
    return {
        "date": day_iso,
        "shift": shift,
        "heading": heading,
        "intro": intro,
        "submit": submit,
        "sections": sections,
        "taskIds": TASK_IDS[shift],
        "basisNote": basis_note,
        "source": prep_basis_for(c, day_iso if shift != "closing" else (d + timedelta(days=1)).isoformat())["source"],
    }


def _yesterday_closing_note(c, day_iso):
    y = (date.fromisoformat(day_iso) - timedelta(days=1)).isoformat()
    try:
        row = c.execute(
            "SELECT staff, at, payload FROM kitchen_shift_checks WHERE date=? AND shift='closing'",
            (y,),
        ).fetchone()
    except Exception:
        row = None
    if not row:
        return "No closing checklist submitted yesterday."
    try:
        payload = json.loads(row["payload"] if hasattr(row, "keys") else row[2])
    except Exception:
        payload = {}
    note = str(payload.get("dayComments") or "").strip()
    staff = row["staff"] if hasattr(row, "keys") else row[0]
    at = row["at"] if hasattr(row, "keys") else row[1]
    if note:
        return f"Yesterday {staff} at {at[11:16]}: {note}"
    short = ((payload.get("taskComments") or {}).get("short_note") or "").strip()
    if short:
        return f"Yesterday {staff}: {short}"
    return f"Closing checklist submitted yesterday by {staff} at {at[11:16]}. No extra note."


def submissions_for(c, day_iso):
    try:
        rows = c.execute(
            "SELECT date, shift, staff, at, payload FROM kitchen_shift_checks WHERE date=?",
            (day_iso,),
        ).fetchall()
    except Exception:
        return {}
    out = {}
    for r in rows:
        rec = dict(r) if hasattr(r, "keys") else {
            "date": r[0], "shift": r[1], "staff": r[2], "at": r[3], "payload": r[4]
        }
        try:
            rec["payload"] = json.loads(rec["payload"] or "{}")
        except Exception:
            rec["payload"] = {}
        out[rec["shift"]] = rec
    return out


def shift_status(day_iso, shift, submitted, now_dt, today_iso):
    if submitted:
        return "done"
    if day_iso > today_iso:
        return "upcoming"
    due = SHIFT_DUE[shift]
    if day_iso < today_iso:
        return "overdue"
    hm = now_dt.strftime("%H:%M")
    if hm < due:
        return "upcoming"
    later = [s for s in SHIFTS if SHIFT_DUE[s] > due]
    if later and hm >= SHIFT_DUE[later[0]]:
        return "overdue"
    return "due"


def day_board(c, day_iso, now_dt=None, today_iso=None):
    srv = _srv()
    now_dt = now_dt or srv.now()
    today_iso = today_iso or srv.today()
    submitted = submissions_for(c, day_iso)
    tiles = []
    done = 0
    for shift in SHIFTS:
        rec = submitted.get(shift)
        status = shift_status(day_iso, shift, bool(rec), now_dt, today_iso)
        if status == "done":
            done += 1
        tiles.append({
            "shift": shift,
            "label": SHIFT_LABEL[shift],
            "from": SHIFT_FROM[shift],
            "due": SHIFT_DUE[shift],
            "status": status,
            "staff": rec["staff"] if rec else None,
            "at": rec["at"] if rec else None,
        })
    prompt = None
    if day_iso == today_iso:
        pending = [t for t in tiles if t["status"] in ("due", "overdue")]
        if pending:
            shift = pending[0]["shift"]
            weekday = WEEKDAYS[date.fromisoformat(day_iso).weekday()]
            meta = PROMPT[shift]
            prompt = {
                "shift": shift,
                "title": meta["title"],
                "body": meta["body"].format(weekday=weekday),
                "button": meta["button"],
            }
    d = date.fromisoformat(day_iso)
    return {
        "date": day_iso,
        "label": d.strftime("%A, %B ") + str(d.day),
        "done": done,
        "total": 3,
        "tiles": tiles,
        "prompt": prompt,
        "laterMinutes": 15,
    }


def boards_payload(c, today_iso, now_dt):
    today = date.fromisoformat(today_iso)
    tomorrow = (today + timedelta(days=1)).isoformat()
    upcoming = [(today + timedelta(days=i)).isoformat() for i in range(2, 7)]
    return {
        "today": day_board(c, today_iso, now_dt, today_iso),
        "tomorrow": day_board(c, tomorrow, now_dt, today_iso),
        "upcoming": [day_board(c, d, now_dt, today_iso) for d in upcoming],
        "shifts": list(SHIFTS),
        "due": SHIFT_DUE,
    }


def attach_day_state(state, c):
    ensure_schema(c)
    now_dt = _srv().now()
    state["kitchen_shifts"] = boards_payload(c, state["today"], now_dt)
    # Keep the viewed date's board handy when staff open another day.
    if state.get("date") and state["date"] != state["today"]:
        state["kitchen_shifts"]["view"] = day_board(c, state["date"], now_dt, state["today"])
    return state


def get_checklist(day_iso, shift):
    if shift not in SHIFTS:
        return 400, {"error": "Unknown kitchen shift."}
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_iso or ""):
        return 400, {"error": "Choose the checklist date."}
    c = _srv().db()
    try:
        ensure_schema(c)
        sold = sold_today_items(c, day_iso) if shift == "mid" else None
        spec = checklist_spec(c, day_iso, shift, sold)
        rec = submissions_for(c, day_iso).get(shift)
        spec["submitted"] = None
        if rec:
            spec["submitted"] = {"staff": rec["staff"], "at": rec["at"], "payload": rec["payload"]}
        spec["openingMissed"] = False
        if shift == "mid":
            opening = submissions_for(c, day_iso).get("opening")
            spec["openingMissed"] = opening is None
            spec["openingDone"] = opening is not None
        return 200, spec
    finally:
        c.close()


def submit_checklist(b):
    srv = _srv()
    d = str(b.get("checklistDate") or b.get("date") or "").strip()
    shift = str(b.get("shift") or "").strip().lower()
    if shift not in SHIFTS:
        return 400, {"error": "Unknown kitchen shift."}
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return 400, {"error": "Choose the checklist date."}
    staff, err = srv.check_staff(b)
    if err:
        return 400, {"error": err, "staff": True}
    tasks_in = b.get("tasks") if isinstance(b.get("tasks"), dict) else {}
    tasks = {}
    for k in TASK_IDS[shift]:
        v = str(tasks_in.get(k) or "").strip().lower()
        v = "na" if v == "n/a" else v
        if v not in ("done", "na"):
            return 400, {"error": f"Mark Done or N/A for every task (missing: {k})"}
        tasks[k] = v
    cm_in = b.get("taskComments") if isinstance(b.get("taskComments"), dict) else {}
    comments = {k: str(cm_in[k]).strip()[:300] for k in TASK_IDS[shift] if str(cm_in.get(k) or "").strip()}
    payload = {
        "tasks": tasks,
        "taskComments": comments,
        "dayComments": str(b.get("dayComments") or "").strip()[:1000],
    }
    ts = srv.now().strftime("%Y-%m-%d %H:%M:%S")
    c = srv.db()
    try:
        ensure_schema(c)
        c.execute(
            """INSERT INTO kitchen_shift_checks(date, shift, staff, at, payload) VALUES(?,?,?,?,?)
               ON CONFLICT(date, shift) DO UPDATE SET staff=excluded.staff, at=excluded.at, payload=excluded.payload""",
            (d, shift, staff, ts, json.dumps(payload)),
        )
        c.execute(
            "INSERT INTO audit(date,at,staff,action,detail) VALUES(?,?,?,?,?)",
            (d, ts, staff, "kitchen_shift", json.dumps({"shift": shift})[:500]),
        )
        c.commit()
    finally:
        c.close()
    return 200, {"ok": True, "staff": staff, "at": ts, "shift": shift, "date": d}
