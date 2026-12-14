"""Owner board for United Silkwood.

Reads sales, fuel commission, supplier bills, staff hours, and pay rates the
portal already stores. Targets, planned hours by area, and recipes are typed
on these pages. Nothing here is sent to Xero and nothing is paid.

Fuel income on the weekly statement is commission (ex GST), not pump sales.
Shop sales include the kitchen. Invoice COGS is the goods on supplier bills.
United fuel direct debits stay out of that cost, because the commission is
already after the fuel cost. Last year is a month's daily average: there is
no day-by-day file for last year.
"""
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

import portal

AREAS = (("kitchen", "Kitchen (BOH)"), ("shop", "Shop / site (FOH)"))
AREA_LABEL = dict(AREAS)
SCOPES = (("day", "Daily"), ("week", "Weekly"), ("month", "Monthly"))
# kind is how the number is shown. higher is whether beating the figure is good.
METRICS = (
    ("shop_sales", "Shop sales", "money", True),
    ("kitchen_sales", "Kitchen sales", "money", True),
    ("fuel_litres", "Fuel litres", "litres", True),
    ("gp_pct", "Gross profit %", "pct", True),
    ("wage_pct", "Wage % of sales", "pct", False),
)
METRIC_LABEL = {key: label for key, label, _kind, _higher in METRICS}
METRIC_KIND = {key: kind for key, _label, kind, _higher in METRICS}
METRIC_HIGHER = {key: higher for key, _label, _kind, higher in METRICS}
PACE_METRICS = {"shop_sales", "kitchen_sales", "fuel_litres"}
BAND = Decimal("0.05")

def clean_area(value):
    text = " ".join(str(value or "").split()).lower()
    if text in ("", "unset", "not set"):
        return ""
    if text not in AREA_LABEL:
        raise ValueError("Choose Kitchen, Shop / site, or leave the area blank.")
    return text


def area_select(selected):
    selected = selected or ""
    options = ['<option value="">Not set</option>']
    for key, label in AREAS:
        mark = " selected" if selected == key else ""
        options.append(f'<option value="{key}"{mark}>{portal.h(label)}</option>')
    return f'<label class="f">Area<select name="area">{"".join(options)}</select></label>'


def flag(actual, benchmark, higher_is_better, band=BAND):
    """ok, warn, bad, or None when there is nothing to compare.

    Amber is within 5% of the benchmark. A percent is compared as a number,
    so 45 against a target of 47 is about 4% short.
    """
    if actual is None or benchmark is None:
        return None
    actual = Decimal(str(actual))
    benchmark = Decimal(str(benchmark))
    if benchmark == 0:
        if actual == benchmark:
            return "ok"
        if higher_is_better:
            return "ok" if actual > 0 else "bad"
        return "bad" if actual > 0 else "ok"
    gap = (actual - benchmark) / abs(benchmark)
    if higher_is_better:
        if gap >= 0:
            return "ok"
        if gap >= -band:
            return "warn"
        return "bad"
    if gap <= 0:
        return "ok"
    if gap <= band:
        return "warn"
    return "bad"


def pill(mark, higher):
    if mark == "ok":
        label, cls = ("Ahead", "ok") if higher else ("On track", "ok")
    elif mark == "warn":
        label, cls = "Close", "warn"
    elif mark == "bad":
        label, cls = ("Behind", "bad") if higher else ("Over", "bad")
    else:
        return '<span class="pill">No compare</span>'
    return f'<span class="pill {cls}">{label}</span>'


def _cents(amount):
    return portal._cents(amount)


def suggest_price(cost_ex, target_gp, gst=True, step_cents=10):
    """Sell price at or above the target gross profit.

    Inc GST when the dish attracts GST, otherwise ex GST. Rounded to the
    nearest 5c or 10c. If that nearest price would sit under the target, the
    next step up is used.
    target_gp is a fraction, such as 0.45.
    """
    cost = Decimal(str(cost_ex))
    target = Decimal(str(target_gp))
    step = Decimal(int(step_cents))
    if cost < 0 or step not in (Decimal(5), Decimal(10)):
        return None
    if not (Decimal("0") < target < Decimal("1")):
        return None
    if cost == 0:
        return Decimal("0.00")
    sell_ex = cost / (Decimal(1) - target)
    raw = sell_ex * (Decimal("1.1") if gst else Decimal(1))
    cents = raw * Decimal(100)

    def gp_of(price_cents):
        price = price_cents / Decimal(100)
        if price <= 0:
            return Decimal("-1")
        ex = (price / Decimal("1.1")) if gst else price
        if ex <= 0:
            return Decimal("-1")
        return (ex - cost) / ex

    nearest = (cents / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step
    chosen = nearest if nearest > 0 else step
    if gp_of(chosen) + Decimal("0.0000001") < target:
        chosen = (cents / step).to_integral_value(rounding=ROUND_CEILING) * step
        if chosen <= 0:
            chosen = step
        while gp_of(chosen) + Decimal("0.0000001") < target and chosen < Decimal("100000000"):
            chosen += step
    return (chosen / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def gp_ratio(sell_inc, cost_ex, gst):
    if sell_inc is None or cost_ex is None:
        return None
    sell = Decimal(str(sell_inc))
    cost = Decimal(str(cost_ex))
    ex = (sell / Decimal("1.1")) if gst else sell
    if ex <= 0:
        return None
    return (ex - cost) / ex


def what_if(base, volume_pct, price_pct, gp_pct, hours, litres):
    """Scale one week. 100 on volume or price means unchanged.

    Volume moves shop sales, online sales, and invoice COGS. Price moves shop
    and online sales only. Fuel commission follows litres, not the board price.
    A GP% replaces invoice COGS with the cost that margin implies on shop sales.
    Wage cost follows hours. Rent and other bills stay put.
    Kitchen is inside shop sales and is not added again.
    """
    volume = Decimal(str(volume_pct)) / Decimal(100)
    price = Decimal(str(price_pct)) / Decimal(100)
    fuel = _cents(base["fuel"])
    base_litres = Decimal(str(base["litres"] or 0))
    if litres is not None and base_litres > 0:
        fuel = _cents(fuel * (Decimal(str(litres)) / base_litres))
    shop = _cents(Decimal(str(base["shop"] or 0)) * volume * price)
    kitchen = _cents(Decimal(str(base["kitchen"] or 0)) * volume * price)
    online = None
    if base["online"] is not None:
        online = _cents(Decimal(str(base["online"])) * volume * price)
    note = "Invoice COGS moves with sales volume. A price change does not change that cost."
    if gp_pct is None:
        cogs = _cents(Decimal(str(base["cogs"] or 0)) * volume)
    else:
        margin = Decimal(str(gp_pct)) / Decimal(100)
        cogs = _cents(shop * (Decimal(1) - margin))
        note = "COGS is the cost this GP% implies on shop sales. Fuel commission is already a margin and is not in that cost."
    wages = base["wages"]
    base_hours = Decimal(str(base["hours"] or 0))
    if wages is not None and hours is not None and base_hours > 0:
        wages = _cents(Decimal(str(wages)) * (Decimal(str(hours)) / base_hours))
    elif wages is not None:
        wages = _cents(wages)
    other = _cents(base["other"] or 0)
    sales = fuel + shop + (online or Decimal("0.00"))
    net = None if wages is None else _cents(sales - cogs - wages - other)
    return {
        "fuel": fuel, "shop": shop, "kitchen": kitchen, "online": online,
        "cogs": cogs, "wages": wages, "other": other, "sales": sales, "net": net,
        "litres": Decimal(str(litres if litres is not None else base["litres"] or 0)),
        "note": note,
    }


def _num(text, label, low, high, places=2, required=False):
    raw = (text or "").strip().replace(",", "").replace("$", "").replace("%", "")
    if raw == "":
        if required:
            raise ValueError(f"Enter {label}.")
        return None
    if not re.fullmatch(r"\d{1,9}(\.\d{1,2})?", raw):
        raise ValueError(f"{label} must be a number.")
    number = Decimal(raw)
    if number < Decimal(str(low)) or number > Decimal(str(high)):
        raise ValueError(f"{label} must be between {low} and {high}.")
    quant = Decimal("0.01") if places == 2 else Decimal("0.1")
    return number.quantize(quant, rounding=ROUND_HALF_UP)


def _monday(c, query):
    raw = (query or {}).get("week") or ""
    if raw:
        try:
            anchor = date.fromisoformat(portal.need_date(raw, "week"))
        except ValueError:
            return portal.week_monday(portal.anchor_day(c)), "Week must be YYYY-MM-DD."
    else:
        anchor = portal.anchor_day(c)
    if anchor < date(2024, 1, 1) or anchor > portal.today() + timedelta(days=400):
        return portal.week_monday(portal.anchor_day(c)), "Choose a week from 2024 onward."
    return portal.week_monday(anchor), ""


def week_bar(path, monday, extra=""):
    prev_w = (monday - timedelta(days=7)).isoformat()
    next_w = (monday + timedelta(days=7)).isoformat()
    tail = ("&" + extra) if extra else ""
    return f'''<div class="weekbar"><a class="btn ghost sm" href="{path}?week={prev_w}{tail}">Previous week</a>
<form method="get" action="{path}"><label class="f">Week of<input type="date" name="week" value="{monday.isoformat()}"></label>
<button class="btn sm" type="submit">Show</button></form>
<a class="btn ghost sm" href="{path}?week={next_w}{tail}">Next week</a></div>'''


def _fmt(amount, kind):
    if amount is None:
        return "—"
    if kind == "litres":
        return portal.litres(amount)
    if kind == "pct":
        return f"{Decimal(str(amount)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"
    if kind == "hours":
        return portal.hours_text(amount) + " h"
    return portal.money(amount)


def _ex(amount):
    if amount is None:
        return None
    return _cents(Decimal(str(amount)) / portal.GST_DIVISOR)


def _sum_optional(values):
    known = [Decimal(str(value)) for value in values if value is not None]
    if not known:
        return None
    return sum((_cents(value) for value in known), Decimal("0.00"))


def progress_window(start, end, through):
    """Days elapsed against the length of the period. A finished period is not paced."""
    length = (end - start).days + 1
    cap = portal.today()
    if through:
        cap = min(cap, date.fromisoformat(through))
    last = min(end, cap)
    if last < start:
        return 0, length, True
    elapsed = (last - start).days + 1
    return elapsed, length, last < end


def active_target(c, scope, metric, on_date):
    row = portal.one(c.execute(
        """SELECT amount FROM portal_targets
           WHERE scope=? AND metric=? AND effective_from<=?
           ORDER BY effective_from DESC LIMIT 1""",
        (scope, metric, on_date.isoformat()),
    ))
    if not row:
        return None
    return Decimal(str(row["amount"]))


def save_target(c, user, scope, metric, effective, amount):
    c.execute(
        """INSERT INTO portal_targets(scope,metric,effective_from,amount,updated_at,updated_by)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(scope,metric,effective_from) DO UPDATE SET
             amount=excluded.amount, updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
        (scope, metric, effective, float(amount), portal.stamp(), user["username"]),
    )


def clear_target(c, scope, metric, effective):
    c.execute(
        "DELETE FROM portal_targets WHERE scope=? AND metric=? AND effective_from=?",
        (scope, metric, effective),
    )


def metrics_for(c, start, end):
    """Shop and kitchen are inc GST. GP% and wage% are percents, such as 45.0."""
    sales = portal.sales_between(c, start, end)
    shop = None
    covered = Decimal("0")
    gp = Decimal("0")
    gp_seen = False
    if sales:
        shop_bits = [row["shop"] for row in sales if row["shop"] is not None]
        shop = sum((Decimal(str(bit)) for bit in shop_bits), Decimal("0")) if shop_bits else None
        for row in sales:
            if row.get("covered_ex"):
                covered += Decimal(str(row["covered_ex"]))
                gp += Decimal(str(row.get("gp") or 0))
                gp_seen = True
    kitchen_map = portal.kitchen_sales_by_date(c)
    kitchen_bits = []
    day = start
    while day <= end:
        if day.isoformat() in kitchen_map:
            kitchen_bits.append(Decimal(str(kitchen_map[day.isoformat()])))
        day += timedelta(days=1)
    kitchen = sum(kitchen_bits, Decimal("0")) if kitchen_bits else None
    litres_map = portal.fuel_litres_by_date(c)
    litre_bits = [Decimal(str(litres_map[iso])) for iso in litres_map if start.isoformat() <= iso <= end.isoformat()]
    litres = sum(litre_bits, Decimal("0")) if litre_bits else None
    gp_pct = None
    if gp_seen and covered > 0:
        gp_pct = (gp / covered * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    wages = portal.wages_for_range(c, start, end)
    return {
        "shop_sales": shop,
        "kitchen_sales": kitchen,
        "fuel_litres": litres,
        "gp_pct": gp_pct,
        "wage_pct": wages["ratio"],
        "days": len(sales),
        "wages": wages,
    }


def _ly_plu_amount(c, day, field):
    """Shop, Roadhouse, or fuel litres from the PLU month when the monthly file has no figure."""
    key = f"{day.year - 1:04d}-{day.month:02d}"
    data = portal.compare().load_month(c, key)
    if not isinstance(data, dict):
        return None, None
    days = data.get("days")
    if field == "shop_sales_inc":
        amount = data.get("shopInc")
    elif field == "fuel_litres":
        amount = data.get("fuelLitres")
    elif field == "food_sales_inc":
        amount = None
        for dept in data.get("departments") or []:
            if isinstance(dept, dict) and str(dept.get("name") or "").casefold() == "roadhouse":
                amount = dept.get("salesInc")
                break
    else:
        amount = None
    if amount is None:
        return None, None
    try:
        count = int(days) if days else 0
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        count = portal.month_last_day(date(day.year - 1, day.month, 1)).day
    return Decimal(str(amount)), count


def ly_daily(c, day, field):
    """One day's share of last year's month. None when that month was not supplied.

    The monthly file wins. If that figure was never posted, the PLU month is
    used: shop sales, the Roadhouse group for the kitchen, and fuel litres.
    """
    row = portal.last_year_month_row(c, date(day.year, day.month, 1))
    amount = None if not row else row.get(field)
    dim = None
    if amount is None:
        amount, dim = _ly_plu_amount(c, day, field)
    else:
        amount = Decimal(str(amount))
    if amount is None:
        return None
    if not dim:
        dim = portal.month_last_day(date(day.year - 1, day.month, 1)).day
    if dim <= 0:
        return None
    return Decimal(str(amount)) / Decimal(dim)


def ly_range(c, start, end, field):
    total = Decimal("0")
    seen = False
    day = start
    while day <= end:
        part = ly_daily(c, day, field)
        if part is not None:
            total += part
            seen = True
        day += timedelta(days=1)
    if not seen:
        return None
    return _cents(total) if field != "fuel_litres" else total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _judge_metric(actual, target, last_year, metric, elapsed, length, in_progress):
    higher = METRIC_HIGHER[metric]
    kind = METRIC_KIND[metric]
    if actual is None:
        return None, "No figure for this period."
    if target is not None:
        bench = Decimal(str(target))
        detail = f"Target {_fmt(bench, kind)}"
        if metric in PACE_METRICS and in_progress and length:
            bench = Decimal(str(target)) * Decimal(elapsed) / Decimal(length)
            detail = (
                f"Target {_fmt(target, kind)} · pace {_fmt(bench, kind)} "
                f"for {elapsed} of {length} days"
            )
        return flag(actual, bench, higher), detail
    if last_year is not None:
        return flag(actual, last_year, higher), "Last year's daily average for that month. Not the same weekday."
    return None, "No target or last-year figure."


def goods_and_other(c, start, end):
    """Ex-GST split of supplier bills. Other is the operating-expense bucket."""
    import portal_categories as categories
    bills = portal.bills_between(c, start, end, False, [])
    overrides = categories.load_overrides(c)
    items = categories.load_item_overrides(c)
    goods = Decimal("0.00")
    other = Decimal("0.00")
    missing = 0
    for bill in bills:
        source = categories.load_lines(bill.get("lines"))
        if not source:
            missing += 1
        override = overrides.get(categories.supplier_key(bill["supplier"]))
        parts = categories.classify_bill(bill["supplier"], source, bill.get("inc_gst") or 0, override, items)
        inc_total = sum(parts.values(), Decimal("0"))
        ex = _cents(bill.get("ex_gst") or 0)
        if inc_total == 0:
            other += ex
            continue
        shares = {cat: _cents(ex * (inc / inc_total)) for cat, inc in parts.items()}
        drift = ex - sum(shares.values(), Decimal("0.00"))
        if drift and shares:
            largest = max(shares, key=lambda key: abs(shares[key]))
            shares[largest] += drift
        for cat, amount in shares.items():
            if cat == "Other":
                other += amount
            else:
                goods += amount
    return {"goods": goods, "other": other, "bills": len(bills), "missing": missing}


def rent_ex(c, start, end):
    import portal_pnl
    coverage = portal_pnl.rent_coverage(portal_pnl.load_rent_rates(c), start, end)
    return coverage["amount"], coverage["days"]


def _commission(c, start, end):
    rows = portal.commission_between(c, start, end)
    if not rows:
        return None, None
    amount = _sum_optional(row["amount"] for row in rows)
    litres = _sum_optional(
        row["litres"] if row["litres"] is not None else _sum_optional([row["ulp_l"], row["diesel_l"], row["pulp_l"]])
        for row in rows
    )
    return amount, litres


def week_statement(c, monday, until=None):
    """Monday-start week. `until` shortens it, for a same-days comparison."""
    end = until or (monday + timedelta(days=6))
    if end < monday:
        end = monday
    if end > monday + timedelta(days=6):
        end = monday + timedelta(days=6)
    prev = monday - timedelta(days=7)
    sales = portal.sales_between(c, monday, end)
    shop_inc = _sum_optional(row["shop"] for row in sales) if sales else None
    fuel_pump = _sum_optional(row["fuel"] for row in sales) if sales else None
    covered = Decimal("0")
    gp_dollars = Decimal("0")
    for row in sales:
        if row.get("covered_ex"):
            covered += Decimal(str(row["covered_ex"]))
            gp_dollars += Decimal(str(row.get("gp") or 0))
    gp_pct = (gp_dollars / covered * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if covered else None
    kitchen_inc = metrics_for(c, monday, end)["kitchen_sales"]
    shop_only_inc = None
    kitchen_over = False
    if shop_inc is not None:
        kitchen_part = kitchen_inc or Decimal("0")
        shop_only_inc = shop_inc - kitchen_part
        if shop_only_inc < 0:
            shop_only_inc = Decimal("0")
            kitchen_over = True
    fuel_comm, comm_litres = _commission(c, monday, end)
    litre_map = metrics_for(c, monday, end)["fuel_litres"]
    litres = litre_map if litre_map is not None else comm_litres
    online_rows = portal.online_days_between(c, monday, end)
    online_inc = None if online_rows is None else sum((Decimal(str(row["total"] or 0)) for row in online_rows), Decimal("0"))
    costs = goods_and_other(c, monday, end)
    rent, rent_days = rent_ex(c, monday, end)
    wages = portal.wages_for_range(c, monday, end)
    wage_cost = wages["wages_incl"]
    shop_ex = _ex(shop_inc)
    kitchen_ex = _ex(kitchen_inc)
    shop_only_ex = _ex(shop_only_inc)
    online_ex = None if online_inc is None else _ex(online_inc)
    sales_ex = _sum_optional([fuel_comm, shop_ex, online_ex])
    other = _cents((costs["other"] or 0) + (rent or 0))
    cogs = costs["goods"]
    gross = None if sales_ex is None else _cents(sales_ex - cogs)
    net = None
    if gross is not None and wage_cost is not None:
        net = _cents(gross - wage_cost - other)
    through = portal.data_through(c)
    elapsed, length, in_progress = progress_window(monday, end, through)
    targets = {metric: active_target(c, "week", metric, monday) for metric, *_rest in METRICS}
    return {
        "monday": monday, "end": end, "prev": prev, "days": len(sales),
        "shop_inc": shop_inc, "kitchen_inc": kitchen_inc, "shop_only_inc": shop_only_inc,
        "shop_ex": shop_ex, "kitchen_ex": kitchen_ex, "shop_only_ex": shop_only_ex,
        "fuel_comm": fuel_comm, "fuel_pump": fuel_pump, "litres": litres,
        "online_inc": online_inc, "online_ex": online_ex, "sales_ex": sales_ex,
        "cogs": cogs, "other_bills": costs["other"], "rent": rent, "rent_days": rent_days,
        "other": other, "bills": costs["bills"], "missing_lines": costs["missing"],
        "wages": wage_cost, "wage_pct": wages["ratio"], "wage_note": portal.missing_rate_note(wages["bill"]),
        "gp_pct": gp_pct, "gross": gross, "net": net, "kitchen_over": kitchen_over,
        "elapsed": elapsed, "length": length, "in_progress": in_progress,
        "targets": targets,
        "ly_shop": ly_range(c, monday, monday + timedelta(days=max(elapsed, 1) - 1), "shop_sales_inc"),
        "ly_food": ly_range(c, monday, monday + timedelta(days=max(elapsed, 1) - 1), "food_sales_inc"),
        "ly_litres": ly_range(c, monday, monday + timedelta(days=max(elapsed, 1) - 1), "fuel_litres"),
        "hours": _hours_total(c, monday, end),
    }


def _hours_total(c, start, end):
    total = Decimal("0")
    seen = False
    for shift in portal.roster_between(c, start, end):
        total += Decimal(str(shift["hours"]))
        seen = True
    return total if seen else Decimal("0")


def _delta(current, previous, higher):
    if current is None or previous is None or previous == 0:
        return ""
    change = Decimal(str(current)) - Decimal(str(previous))
    pct = abs(change / Decimal(str(previous)) * Decimal(100))
    if change == 0:
        return '<span class="trend up">Level with last week</span>'
    word = "up" if change > 0 else "down"
    good = change > 0 if higher else change < 0
    cls = "up" if good else "down"
    shown = pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f'<span class="trend {cls}">{shown}% {word} on last week</span>'


def _statement_rows(c, current):
    span = max(current["elapsed"], 1)
    prev = week_statement(c, current["prev"], current["prev"] + timedelta(days=span - 1))
    current = dict(current)
    current["same_days"] = span < 7
    higher_sales = True
    rows = []

    def add(key, label, note, amount, previous, kind, mark, detail, higher):
        rows.append({
            "key": key, "label": label, "note": note, "amount": amount, "previous": previous,
            "kind": kind, "mark": mark, "detail": detail, "higher": higher,
        })

    shop_mark, shop_detail = _judge_metric(
        current["shop_inc"], current["targets"]["shop_sales"], current["ly_shop"],
        "shop_sales", current["elapsed"], current["length"], current["in_progress"],
    )
    food_mark, food_detail = _judge_metric(
        current["kitchen_inc"], current["targets"]["kitchen_sales"], current["ly_food"],
        "kitchen_sales", current["elapsed"], current["length"], current["in_progress"],
    )
    add("fuel", "Fuel commission", "Ex GST. The station margin, not pump sales.",
        current["fuel_comm"], prev["fuel_comm"], "money", None, "No commission target. Last year has no commission.", True)
    add("shop", "Shop sales", "Ex GST. Includes the kitchen.",
        current["shop_ex"], prev["shop_ex"], "money", shop_mark, shop_detail, higher_sales)
    add("kitchen", "Kitchen", "Ex GST. Already inside shop sales, not added again.",
        current["kitchen_ex"], prev["kitchen_ex"], "money", food_mark, food_detail, higher_sales)
    add("shop-only", "Shop excluding kitchen", "Ex GST.",
        current["shop_only_ex"], prev["shop_only_ex"], "money", None, "The shop target is the whole shop, including the kitchen.", True)
    if current["online_ex"] is not None or prev["online_ex"] is not None:
        add("online", "Online orders", "Bopple gross, ex GST. Not in the till.",
            current["online_ex"], prev["online_ex"], "money", None, "No online target.", True)
    add("sales", "Total income", "Fuel commission plus shop plus online.",
        current["sales_ex"], prev["sales_ex"], "money", None, "No single target covers commission, shop, and online together.", True)
    add("cogs", "COGS", "Goods on supplier bills, ex GST, by bill date. Not stock used.",
        current["cogs"], prev["cogs"], "money", None, "No COGS target. United fuel debits are not in this line.", False)
    add("gross", "Gross profit", "Total income minus COGS.",
        current["gross"], prev["gross"], "money", None, "No gross-profit target. The GP% target is the till margin, shown below.", True)
    wage_target = None
    if current["targets"]["wage_pct"] is not None and current["sales_ex"] is not None:
        wage_target = current["sales_ex"] * Decimal(str(current["targets"]["wage_pct"])) / Decimal(100)
    wage_mark = flag(current["wages"], wage_target, False) if wage_target is not None else None
    wage_detail = (
        f"From the wage % target, {_fmt(current['targets']['wage_pct'], 'pct')} of total income."
        if wage_target is not None else "No wage % target, so this dollar line is not coloured."
    )
    add("wages", "Wages", "Employee wages including super, plus contract costs. Not the Xero wage accounts.",
        current["wages"], prev["wages"], "money", wage_mark, wage_detail, False)
    add("other", "Other expenses", "Other supplier bills, ex GST, plus the daily portal rent.",
        current["other"], prev["other"], "money", None, "No target for other expenses. Xero's monthly costs are not spread into the week.", False)
    add("net", "Net", "Gross profit minus wages minus other expenses.",
        current["net"], prev["net"], "money", None, "No net target. Colour on the lines above follows a target or last year where one exists.", True)
    return rows


def _row_class(mark):
    return {"ok": "ok", "warn": "low", "bad": "negative"}.get(mark or "", "")


def statement_table(rows, same_days=False):
    body = []
    cards = []
    for row in rows:
        cls = _row_class(row["mark"])
        amount = _fmt(row["amount"], row["kind"])
        previous = _fmt(row["previous"], row["kind"])
        body.append(
            f'<tr class="{cls}" id="pnl-{row["key"]}"><th scope="row">{portal.h(row["label"])}'
            f'<small>{portal.h(row["note"])}</small></th>'
            f'<td class="num">{amount}{_delta(row["amount"], row["previous"], row["higher"])}</td>'
            f'<td class="num">{previous}</td>'
            f'<td>{pill(row["mark"], row["higher"])}<span class="mini">{portal.h(row["detail"])}</span></td></tr>'
        )
        cards.append(
            f'<article class="board-card" id="pnl-card-{row["key"]}"><div class="lbl">{portal.h(row["label"])}</div>'
            f'<b>{amount}</b>{_delta(row["amount"], row["previous"], row["higher"])}'
            f'<p class="mini">Last week {previous}</p>{pill(row["mark"], row["higher"])}'
            f'<p class="mini">{portal.h(row["detail"])}</p></article>'
        )
    table = (
        '<div class="hospo-wrap tw"><table class="hospo-table"><thead><tr>'
        '<th>Line</th><th>This week</th><th>' + ("Same days last week" if same_days else "Last week") + '</th><th>Against target or last year</th>'
        f'</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
        f'<div class="hospo-cards">{"".join(cards)}</div>'
    )
    return table


def page_week(c, query):
    monday, error = _monday(c, query)
    current = week_statement(c, monday)
    rows = _statement_rows(c, current)
    same_days = rows and current["elapsed"] < 7
    end = current["end"]
    bits = []
    if error:
        bits.append(f'<p class="alert">{portal.h(error)}</p>')
    if not current["days"]:
        bits.append('<p class="empty">No till sales loaded for this week.</p>')
    if current["kitchen_over"]:
        bits.append('<p class="callout">Kitchen sales are higher than shop sales on a loaded day, so shop excluding kitchen is not taken below zero.</p>')
    if current["wage_note"]:
        bits.append(f'<p class="callout">{portal.h(current["wage_note"])}</p>')
    litres_mark, litres_detail = _judge_metric(
        current["litres"], current["targets"]["fuel_litres"], current["ly_litres"],
        "fuel_litres", current["elapsed"], current["length"], current["in_progress"],
    )
    gp_mark, gp_detail = _judge_metric(
        current["gp_pct"], current["targets"]["gp_pct"], None, "gp_pct",
        current["elapsed"], current["length"], current["in_progress"],
    )
    wage_mark, wage_detail = _judge_metric(
        current["wage_pct"], current["targets"]["wage_pct"], None, "wage_pct",
        current["elapsed"], current["length"], current["in_progress"],
    )
    flags = f'''<section class="grid g3" id="week-flags">
<div class="board-card"><div class="lbl">Fuel litres</div><b>{_fmt(current["litres"], "litres")}</b>{pill(litres_mark, True)}<p class="mini">{portal.h(litres_detail)}</p></div>
<div class="board-card"><div class="lbl">Till GP</div><b>{_fmt(current["gp_pct"], "pct")}</b>{pill(gp_mark, True)}<p class="mini">{portal.h(gp_detail)} Shop GP on covered ex-GST sales. 2026 only.</p></div>
<div class="board-card"><div class="lbl">Wages vs sales</div><b>{_fmt(current["wage_pct"], "pct")}</b>{pill(wage_mark, False)}<p class="mini">{portal.h(wage_detail)} Incl. super, plus contracts, over till sales ex GST.</p></div>
</section>'''
    memo = (
        f'<p class="help">Pump fuel sales were {portal.money(current["fuel_pump"])} inc GST. '
        "They are not income on this page. "
        f'{current["bills"]} supplier bill{"s" if current["bills"] != 1 else ""}. '
        f'{current["missing_lines"]} without line items, filed from the supplier. '
        f'Rent {portal.money(current["rent"])} ex GST'
        + (f' over {current["rent_days"]} days.' if current["rent_days"] else " — no daily rate covers this week.")
        + "</p>"
    )
    return f'''<div class="ph"><h1>Weekly result</h1>
<p>Monday {portal.h(portal.fmt_date(monday.isoformat()))} to Sunday {portal.h(portal.fmt_date(end.isoformat()))}, Australia/Brisbane. {current["days"]} till day{"s" if current["days"] != 1 else ""} loaded{"" if not same_days else f", so last week is the same {current['elapsed']} day" + ("s" if current["elapsed"] != 1 else "")}. Income is ex GST. A green or red line is against a target you set, or against last year's daily average for those days. A line with neither stays plain.</p></div>
{"".join(bits)}{week_bar("/portal/week", monday)}
<section class="board" id="week-pnl">{statement_table(rows, same_days)}{memo}{flags}
<p class="help"><a href="/portal/cogs?week={monday.isoformat()}">COGS by supplier</a> · <a href="/portal/explorer?week={monday.isoformat()}">What-if</a> · <a href="/portal/targets">Targets</a></p>
</section>'''


def _trend(c, end_day):
    monday = portal.week_monday(end_day)
    start = monday - timedelta(days=7 * 11)
    sales = portal.sales_between(c, start, monday + timedelta(days=6))
    kitchen = portal.kitchen_sales_by_date(c)
    litres = portal.fuel_litres_by_date(c)
    weeks = []
    for index in range(12):
        week = start + timedelta(days=7 * index)
        week_end = week + timedelta(days=6)
        rows = [row for row in sales if week.isoformat() <= row["date"] <= week_end.isoformat()]
        total = _sum_optional(row["total"] for row in rows) if rows else None
        shop = _sum_optional(row["shop"] for row in rows) if rows else None
        food_bits = [Decimal(str(kitchen[iso])) for iso in kitchen if week.isoformat() <= iso <= week_end.isoformat()]
        food = sum(food_bits, Decimal("0")) if food_bits else None
        litre_bits = [Decimal(str(litres[iso])) for iso in litres if week.isoformat() <= iso <= week_end.isoformat()]
        litre = sum(litre_bits, Decimal("0")) if litre_bits else None
        weeks.append({"monday": week, "total": total, "shop": shop, "food": food, "litres": litre, "days": len(rows)})
    peak = max((week["total"] or Decimal("0") for week in weeks), default=Decimal("0")) or Decimal("1")
    lines = []
    for week in weeks:
        if week["total"] is None:
            bar = "w0"
            amount = "No sales"
        else:
            height = max(5, min(100, int(round(float(week["total"] / peak) * 20)) * 5))
            bar = f"w{height}"
            amount = portal.money(week["total"])
        lines.append(
            f'<div class="trend-row"><span>{week["monday"].day} {portal.h(week["monday"].strftime("%b"))}</span>'
            f'<span class="trend-bar" role="presentation"><i class="{bar}"></i></span>'
            f'<b>{amount}</b>'
            f'<small>Shop {portal.money(week["shop"]) if week["shop"] is not None else "—"}'
            f' · Kitchen {portal.money(week["food"]) if week["food"] is not None else "—"}'
            f' · {portal.litres(week["litres"]) if week["litres"] is not None else "—"}</small></div>'
        )
    loaded = sum(1 for week in weeks if week["days"])
    return (
        f'<section class="board" id="week-trend"><p class="kicker">Twelve weeks</p><h2>Till sales</h2>'
        f'<p class="help">{loaded} of these weeks have till sales. A week with no file is left blank, not shown as zero. '
        "Kitchen is already inside shop. Fuel litres are the commission file.</p>"
        f'<div class="trend-list">{"".join(lines)}</div></section>'
    )


def _metric_card(c, scope, start, end, title):
    figures = metrics_for(c, start, end)
    through = portal.data_through(c)
    elapsed, length, in_progress = progress_window(start, end, through)
    cards = []
    for metric, label, kind, higher in METRICS:
        target = active_target(c, scope, metric, start)
        last_year = None
        if metric == "shop_sales":
            last_year = ly_range(c, start, end, "shop_sales_inc")
        elif metric == "kitchen_sales":
            last_year = ly_range(c, start, end, "food_sales_inc")
        elif metric == "fuel_litres":
            last_year = ly_range(c, start, end, "fuel_litres")
        mark, detail = _judge_metric(figures[metric], target, last_year, metric, elapsed, length, in_progress)
        cards.append(
            f'<article class="board-card" id="flag-{scope}-{metric}"><div class="lbl">{portal.h(label)}</div>'
            f'<b>{_fmt(figures[metric], kind)}</b>{pill(mark, higher)}'
            f'<p class="mini">{portal.h(detail)}</p></article>'
        )
    return f'<section class="board" id="flags-{scope}"><p class="kicker">{portal.h(title)}</p><div class="grid g2">{"".join(cards)}</div></section>'


def _glance_figure(label, amount, kind, last_week, last_year, ly_label, mark, higher, detail, element_id):
    return (
        f'<article class="board-card" id="{element_id}"><div class="lbl">{portal.h(label)}</div>'
        f'<b>{_fmt(amount, kind)}</b>'
        f'{_delta(amount, last_week, higher).replace("last week", "last week")}'
        f'<p class="mini">Same weekday last week {_fmt(last_week, kind)}</p>'
        f'<p class="mini">{portal.h(ly_label)} {_fmt(last_year, kind)}</p>'
        f'{pill(mark, higher)}<p class="mini">{portal.h(detail)}</p></article>'
    )


def home_section(c):
    """Yesterday against last week and last year's daily average, plus 12 weeks."""
    through = portal.data_through(c)
    if not through:
        body = '<p class="empty">No completed sales day yet.</p>'
        trend = ""
        day = portal.today() - timedelta(days=1)
    else:
        day = date.fromisoformat(through)
        last = day - timedelta(days=7)
        now = metrics_for(c, day, day)
        then = metrics_for(c, last, last)
        ly_shop = ly_daily(c, day, "shop_sales_inc")
        ly_food = ly_daily(c, day, "food_sales_inc")
        ly_litres = ly_daily(c, day, "fuel_litres")
        month_name = date(day.year - 1, day.month, 1).strftime("%B %Y")
        ly_label = f"{month_name} daily average"
        targets_day = {metric: active_target(c, "day", metric, day) for metric, *_rest in METRICS}
        shop_mark, shop_detail = _judge_metric(now["shop_sales"], targets_day["shop_sales"], ly_shop, "shop_sales", 1, 1, False)
        food_mark, food_detail = _judge_metric(now["kitchen_sales"], targets_day["kitchen_sales"], ly_food, "kitchen_sales", 1, 1, False)
        litre_mark, litre_detail = _judge_metric(now["fuel_litres"], targets_day["fuel_litres"], ly_litres, "fuel_litres", 1, 1, False)
        gp_mark, gp_detail = _judge_metric(now["gp_pct"], targets_day["gp_pct"], None, "gp_pct", 1, 1, False)
        fuel_now, _litres_now = _commission(c, day, day)
        fuel_then, _litres_then = _commission(c, last, last)
        named = "Yesterday" if day == portal.today() - timedelta(days=1) else portal.fmt_date(day.isoformat())
        weekday = day.strftime("%A")
        body = f'''<p class="kicker">{portal.h(named)}</p>
<h2>{portal.h(weekday)} {portal.h(portal.fmt_date(day.isoformat()))}</h2>
<p class="help">Latest completed till day. Same weekday last week is that date minus seven days. Last year is a daily average, not that weekday. It uses the monthly file when that figure is posted, otherwise the PLU month: shop sales, Roadhouse for the kitchen, and fuel litres.</p>
<div class="grid g2" id="home-glance">
{_glance_figure("Shop sales", now["shop_sales"], "money", then["shop_sales"], ly_shop, ly_label, shop_mark, True, shop_detail, "glance-shop")}
{_glance_figure("Kitchen sales", now["kitchen_sales"], "money", then["kitchen_sales"], ly_food, ly_label, food_mark, True, food_detail, "glance-kitchen")}
{_glance_figure("Fuel litres", now["fuel_litres"], "litres", then["fuel_litres"], ly_litres, ly_label, litre_mark, True, litre_detail, "glance-fuel")}
{_glance_figure("Fuel commission", fuel_now, "money", fuel_then, None, "Last year has no commission", None, True, "No daily commission target.", "glance-commission")}
{_glance_figure("Till GP", now["gp_pct"], "pct", then["gp_pct"], None, "Last year has no GP", gp_mark, True, gp_detail, "glance-gp")}
</div>'''
        trend = _trend(c, day)
    week_start = portal.week_monday(portal.today())
    month_start = portal.today().replace(day=1)
    month_end = portal.month_last_day(month_start)
    links = (
        '<p class="board-links">'
        '<a class="chip" href="/portal/week">Weekly result</a>'
        '<a class="chip" href="/portal/targets">Targets</a>'
        '<a class="chip" href="/portal/cogs">COGS by supplier</a>'
        '<a class="chip" href="/portal/labour">Labour</a>'
        '<a class="chip" href="/portal/recipes">Menu costing</a>'
        '<a class="chip" href="/portal/explorer">What-if</a></p>'
    )
    return (
        f'<section class="board" id="home-board">{body}{links}</section>{trend}'
        + _metric_card(c, "week", week_start, week_start + timedelta(days=6), "This week against your targets")
        + _metric_card(c, "month", month_start, month_end, "This month against your targets")
    )


def supplier_movement(c, monday):
    end = monday + timedelta(days=6)
    prev = monday - timedelta(days=7)
    prev_end = monday - timedelta(days=1)

    def totals(start, finish):
        found = {}
        for bill in portal.bills_between(c, start, finish, False, []):
            bucket = found.setdefault(bill["supplier"], {"ex": Decimal("0.00"), "bills": 0})
            bucket["ex"] += _cents(bill["ex_gst"] or 0)
            bucket["bills"] += 1
        return found

    current = totals(monday, end)
    previous = totals(prev, prev_end)
    names = sorted(set(current) | set(previous), key=lambda name: name.casefold())
    rows = []
    for name in names:
        now = current.get(name, {"ex": Decimal("0.00"), "bills": 0})
        was = previous.get(name, {"ex": Decimal("0.00"), "bills": 0})
        delta = now["ex"] - was["ex"]
        if was["ex"] == 0 and now["ex"] != 0:
            mark, word = "bad", "New"
        elif was["ex"] == 0:
            mark, word = None, ""
        else:
            mark = flag(now["ex"], was["ex"], False)
            word = {"ok": "Down", "warn": "Close", "bad": "Up"}.get(mark, "")
        rows.append({"name": name, "now": now["ex"], "was": was["ex"], "bills": now["bills"], "delta": delta, "mark": mark, "word": word})
    rows.sort(key=lambda row: (-row["delta"], row["name"].casefold()))
    fuel_now = _fuel_spend(c, monday, end)
    fuel_was = _fuel_spend(c, prev, prev_end)
    return {"rows": rows, "monday": monday, "end": end, "fuel_now": fuel_now, "fuel_was": fuel_was}


def _fuel_spend(c, start, end):
    found = portal.rows(c.execute(
        "SELECT ex_gst FROM portal_spend WHERE bucket='fuel' AND spend_date>=? AND spend_date<=?",
        (start.isoformat(), end.isoformat()),
    ))
    if not found:
        return None
    return sum((_cents(row["ex_gst"] or 0) for row in found), Decimal("0.00"))


def page_cogs(c, query):
    monday, error = _monday(c, query)
    moved = supplier_movement(c, monday)
    alert = f'<p class="alert">{portal.h(error)}</p>' if error else ""
    body = []
    cards = []
    for row in moved["rows"]:
        cls = _row_class(row["mark"])
        pill_html = f'<span class="pill { {"ok":"ok","warn":"warn","bad":"bad"}.get(row["mark"], "") }">{portal.h(row["word"])}</span>' if row["word"] else '<span class="pill">No compare</span>'
        body.append(
            f'<tr class="{cls}"><td>{portal.h(row["name"])}</td><td class="num">{row["bills"]}</td>'
            f'<td class="num">{portal.money(row["now"])}</td><td class="num">{portal.money(row["was"])}</td>'
            f'<td class="num">{portal.money(row["delta"])} {pill_html}</td></tr>'
        )
        cards.append(
            f'<article class="board-card"><div class="lbl">{portal.h(row["name"])}</div><b>{portal.money(row["now"])}</b>'
            f'<p class="mini">Last week {portal.money(row["was"])} · change {portal.money(row["delta"])}</p>{pill_html}</article>'
        )
    table = '<p class="empty">No supplier bills in this week or the week before.</p>' if not body else (
        '<div class="hospo-wrap tw"><table><thead><tr><th>Supplier</th><th>Bills</th><th>This week ex GST</th>'
        '<th>Last week</th><th>Change</th></tr></thead><tbody>'
        + "".join(body) + "</tbody></table></div>"
        f'<div class="hospo-cards">{"".join(cards)}</div>'
    )
    fuel = ""
    if moved["fuel_now"] is not None or moved["fuel_was"] is not None:
        def _loaded(amount):
            return "none loaded" if amount is None else portal.money(amount) + " ex GST"
        fuel = (
            f'<p class="help" id="cogs-fuel">United fuel direct debits were {_loaded(moved["fuel_now"])} this week'
            f' and {_loaded(moved["fuel_was"])} last week. They are not in the supplier table. '
            "Fuel income on the weekly result is commission, which is already after that cost.</p>"
        )
    return f'''<div class="ph"><h1>COGS by supplier</h1>
<p>Supplier invoices dated this Monday to Sunday, ex GST, against the week before. A cost that is up is marked over. This is bill date, not stock used. Bills with no lines use the supplier's category on the weekly result; this list is every supplier on the bills.</p></div>
{alert}{week_bar("/portal/cogs", monday)}
<section class="board" id="cogs-suppliers">{table}{fuel}</section>'''


def _hours_mark(actual, planned):
    """Over the roster is a cost problem. Well under it is called out too."""
    if planned is None:
        return None
    actual = Decimal(str(actual or 0))
    planned = Decimal(str(planned))
    if planned == 0:
        return "bad" if actual > 0 else None
    gap = (actual - planned) / abs(planned)
    if abs(gap) <= BAND:
        return "ok"
    return "bad" if gap > 0 else "warn"


def _hours_pill(mark):
    if mark == "ok":
        return '<span class="pill ok">On track</span>'
    if mark == "bad":
        return '<span class="pill bad">Over</span>'
    if mark == "warn":
        return '<span class="pill warn">Under</span>'
    return '<span class="pill">No roster</span>'


def _area_actual(c, start, end):
    totals = {"kitchen": Decimal("0"), "shop": Decimal("0"), "": Decimal("0")}
    days = {}
    for shift in portal.roster_between(c, start, end):
        area = shift.get("area") or ""
        if area not in totals:
            area = ""
        hours = Decimal(str(shift["hours"]))
        totals[area] += hours
        bucket = days.setdefault(shift["work_date"], {"kitchen": Decimal("0"), "shop": Decimal("0"), "": Decimal("0")})
        bucket[area] += hours
    return totals, days


def _area_plan(c, start, end):
    totals = {"kitchen": Decimal("0"), "shop": Decimal("0")}
    days = {}
    seen = False
    for row in portal.rows(c.execute(
        "SELECT work_date, area, hours FROM portal_area_roster WHERE work_date>=? AND work_date<=?",
        (start.isoformat(), end.isoformat()),
    )):
        if row["area"] not in totals:
            continue
        seen = True
        hours = Decimal(str(row["hours"]))
        totals[row["area"]] += hours
        days.setdefault(row["work_date"], {})[row["area"]] = hours
    return totals, days, seen


def _area_wages(c, start, end):
    rates = portal.load_rate_index(c)
    buckets = {key: {"hours": Decimal("0"), "incl": Decimal("0.00"), "missing": False, "shifts": 0} for key in ("kitchen", "shop", "")}
    for shift in portal.roster_between(c, start, end):
        area = shift.get("area") or ""
        if area not in buckets:
            area = ""
        hours = Decimal(str(shift["hours"]))
        buckets[area]["hours"] += hours
        buckets[area]["shifts"] += 1
        rate = None if rates is None else rates.get(portal.rate_key(shift["name"]))
        if rate is None:
            buckets[area]["missing"] = True
            continue
        cost = portal.shift_wage(hours, rate, portal.pay_kind(shift["work_date"], shift.get("start_time") or ""))
        buckets[area]["incl"] += cost["incl"]
    for bucket in buckets.values():
        if bucket["missing"]:
            bucket["incl"] = None
        elif bucket["shifts"] == 0:
            bucket["incl"] = None
    return buckets


def page_labour(c, user, query, error=""):
    monday, week_error = _monday(c, query)
    end = monday + timedelta(days=6)
    actual_totals, actual_days = _area_actual(c, monday, end)
    plan_totals, plan_days, planned = _area_plan(c, monday, end)
    wages = portal.wages_for_range(c, monday, end)
    target = active_target(c, "week", "wage_pct", monday)
    mark, detail = _judge_metric(wages["ratio"], target, None, "wage_pct", 7, 7, False)
    by_area = _area_wages(c, monday, end)
    alerts = []
    if error:
        alerts.append(f'<p class="alert">{portal.h(error)}</p>')
    if week_error:
        alerts.append(f'<p class="alert">{portal.h(week_error)}</p>')
    if wages["bill"]["missing"]:
        alerts.append(f'<p class="callout">{portal.h(portal.missing_rate_note(wages["bill"]))}</p>')
    if actual_totals[""] > 0:
        alerts.append(
            f'<p class="callout">{portal.hours_text(actual_totals[""])} h are not split. '
            f'Set Kitchen or Shop / site on <a href="/portal/hours?week={monday.isoformat()}">Staff hours</a>.</p>'
        )
    if not planned:
        alerts.append('<p class="callout">No roster hours for this week. Enter the hours you planned for each area below.</p>')
    head = "".join(
        f'<th>{portal.h((monday + timedelta(days=i)).strftime("%a"))}<small>{(monday + timedelta(days=i)).day}</small></th>'
        for i in range(7)
    )
    body = []
    inputs = []
    for key, label in AREAS:
        cells = []
        for i in range(7):
            iso = (monday + timedelta(days=i)).isoformat()
            got = actual_days.get(iso, {}).get(key, Decimal("0"))
            want = plan_days.get(iso, {}).get(key)
            shown = portal.hours_text(got)
            plan_bit = "—" if want is None else portal.hours_text(want)
            cells.append(f'<td class="num">{shown}<small class="wage">Roster {plan_bit}</small></td>')
            value = "" if want is None else format(want.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")
            inputs.append(
                f'<label class="f">{portal.h(label)} {portal.h(portal.fmt_date(iso))}'
                f'<input name="roster_{key}_{iso}" inputmode="decimal" value="{portal.h(value)}" maxlength="8" aria-label="{portal.h(label)} {iso}"></label>'
            )
        plan_total = plan_totals[key] if planned else None
        row_mark = _hours_mark(actual_totals[key], plan_total)
        cost = by_area[key]["incl"]
        cost_bit = "No rate yet" if by_area[key]["missing"] else (portal.money(cost) if cost is not None else "—")
        body.append(
            f'<tr id="labour-{key}"><th scope="row">{portal.h(label)}{_hours_pill(row_mark)}'
            f'<small>{portal.hours_text(actual_totals[key])} h actual · '
            f'roster {portal.hours_text(plan_total) if plan_total is not None else "—"} · {cost_bit} incl. super</small></th>'
            f'{"".join(cells)}</tr>'
        )
    contracts = portal.contract_between(c, monday, end)
    contract_cost = sum((_cents(row["cost"]) for row in contracts), Decimal("0.00")) if contracts else None
    contract_hours = sum((Decimal(str(row["hours"])) for row in contracts if row["hours"] is not None), Decimal("0")) if contracts else Decimal("0")
    return f'''<div class="ph"><h1>Labour</h1>
<p>Wages against sales, and rostered hours against the hours on staff shifts. Kitchen is back of house. Shop / site is front of house. Contract hours have no area.</p></div>
{"".join(alerts)}{week_bar("/portal/labour", monday)}
<section class="grid g2" id="labour">
<div class="board-card"><div class="lbl">Wages vs sales</div><b>{_fmt(wages["ratio"], "pct")}</b>{pill(mark, False)}
<p class="mini">{portal.h(detail)} {portal.money(wages["wages_incl"])} incl. super and contracts. Till sales ex GST. The same basis as the overview.</p></div>
<div class="board-card"><div class="lbl">Not split</div><b>{portal.hours_text(actual_totals[""])} h</b>
<p class="mini">Contract hours {portal.hours_text(contract_hours)} h · {portal.money(contract_cost) if contract_cost is not None else "—"}. Contracts are in the wage % and not in the kitchen or shop rows.</p></div>
</section>
<section class="card" id="labour-split"><h2>Rostered and actual</h2>
<div class="hospo-wrap tw"><table><thead><tr><th>Area</th>{head}</tr></thead><tbody>{"".join(body) or "<tr><td>No shifts.</td></tr>"}</tbody></table></div>
<p class="help">The small figure is the roster. The main figure is the shift. Over the roster is marked over, and well under it is marked under. Set the area on each shift so the split is real.</p></section>
<section class="card" id="roster-form"><h2>Roster hours</h2>
<p class="help">Hours you planned, by area and day. Not a person's name. Blank clears that day. Nothing here is sent to Xero.</p>
<form method="post" action="/portal/labour"><input type="hidden" name="csrf" value="{portal.h(user["csrf"])}">
<input type="hidden" name="action" value="save_roster"><input type="hidden" name="week" value="{monday.isoformat()}">
<div class="roster-grid">{"".join(inputs)}</div>
<button class="btn" type="submit">Save roster</button></form></section>'''


def save_roster(c, user, form):
    try:
        monday = portal.week_monday(date.fromisoformat(portal.need_date(form.get("week") or "", "week")))
    except ValueError as ex:
        raise ValueError(str(ex))
    for i in range(7):
        day = monday + timedelta(days=i)
        for key, _label in AREAS:
            raw = form.get(f"roster_{key}_{day.isoformat()}")
            hours = _num(raw, f"{AREA_LABEL[key]} on {portal.fmt_date(day.isoformat())}", 0, 200)
            if hours is None:
                c.execute("DELETE FROM portal_area_roster WHERE work_date=? AND area=?", (day.isoformat(), key))
                continue
            c.execute(
                """INSERT INTO portal_area_roster(work_date,area,hours,updated_at,updated_by)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(work_date,area) DO UPDATE SET
                     hours=excluded.hours, updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
                (day.isoformat(), key, float(hours), portal.stamp(), user["username"]),
            )
    return monday


def catalog_index(c):
    data = portal.parity().load_blob(c, "product-search")
    found = {}
    if not isinstance(data, dict):
        return found
    for row in data.get("products") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        code = str(row[0]).strip()
        if not code or code in found:
            continue
        cost = None if row[5] in (None, "") else Decimal(int(row[5])) / Decimal(100)
        sell = None if row[4] in (None, "") else Decimal(int(row[4])) / Decimal(100)
        gst = not (len(row) > 6 and row[6] == 0)
        found[code] = {"code": code, "name": str(row[1] or code)[:120], "cost_ex": cost, "sell_inc": sell, "gst": gst}
    return found


def live_cost(c, code, on_date, catalog):
    if not code:
        return None, ""
    table = portal.parity().override_table(c)
    chosen = portal.parity().override_on(table, code, on_date.isoformat())
    if chosen is not None:
        return Decimal(chosen["cost_ex_cents"]) / Decimal(100), "cost override"
    item = catalog.get(str(code).strip())
    if item and item["cost_ex"] is not None:
        return item["cost_ex"], "till cost"
    return None, ""


def recipe_rows(c):
    return portal.rows(c.execute(
        "SELECT * FROM portal_recipes WHERE active=1 ORDER BY lower(name), id"
    ))


def recipe_lines(c, recipe_id):
    return portal.rows(c.execute(
        "SELECT * FROM portal_recipe_lines WHERE recipe_id=? ORDER BY sort_order, id",
        (recipe_id,),
    ))


def _line_cost(c, line, today, catalog):
    live, source = live_cost(c, line.get("code") or "", today, catalog)
    if live is not None:
        return live, source
    if line.get("unit_cost_ex") is not None:
        return Decimal(str(line["unit_cost_ex"])), "typed"
    return None, "missing"


def cost_recipe(c, recipe, lines):
    today = portal.today()
    catalog = catalog_index(c)
    priced = []
    total = Decimal("0.00")
    missing = False
    for line in lines:
        unit, source = _line_cost(c, line, today, catalog)
        qty = Decimal(str(line["qty"]))
        extension = None if unit is None else _cents(qty * unit)
        if extension is None:
            missing = True
        else:
            total += extension
        priced.append({**line, "unit": unit, "source": source, "extension": extension})
    gst = bool(recipe.get("gst"))
    sell = None if recipe.get("sell_inc") is None else Decimal(str(recipe["sell_inc"]))
    ratio = None if missing else gp_ratio(sell, total, gst)
    step = int(recipe.get("round_cents") or 10)
    target = Decimal(str(recipe.get("target_gp") or Decimal("0.45")))
    price = None if missing else suggest_price(total, target, gst, step)
    other = 5 if step == 10 else 10
    alt = None if missing else suggest_price(total, target, gst, other)
    return {
        "lines": priced, "cost": None if missing else total, "missing": missing,
        "gp": None if ratio is None else (ratio * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
        "price": price, "alt": alt, "alt_step": other, "gst": gst, "sell": sell, "target": target, "step": step,
    }


def page_recipes(c, user, query, error=""):
    selected = None
    raw_id = (query or {}).get("recipe") or ""
    if raw_id.isdigit():
        selected = portal.one(c.execute("SELECT * FROM portal_recipes WHERE id=? AND active=1", (int(raw_id),)))
    making = (query or {}).get("new") == "1" or selected is not None
    cards = []
    for recipe in recipe_rows(c):
        costed = cost_recipe(c, recipe, recipe_lines(c, recipe["id"]))
        gp = "Cost incomplete" if costed["missing"] else _fmt(costed["gp"], "pct")
        price = "—" if costed["price"] is None else portal.money(costed["price"])
        cards.append(
            f'<a class="board-card recipe-link" href="/portal/recipes?recipe={recipe["id"]}">'
            f'<div class="lbl">{portal.h(recipe["name"])}</div><b>{portal.money(costed["cost"]) if costed["cost"] is not None else "—"}</b>'
            f'<p class="mini">GP {gp} at {portal.money(costed["sell"])} · price for { _fmt(costed["target"] * 100, "pct") } GP {price}</p></a>'
        )
    listing = '<p class="empty">No recipes yet. Add a dish and its ingredients.</p>' if not cards else f'<div class="grid g2" id="recipe-list">{"".join(cards)}</div>'
    alert = f'<p class="alert">{portal.h(error)}</p>' if error else ""
    saved = '<p class="oknote">Saved.</p>' if (query or {}).get("ok") == "saved" else ""
    editor = _recipe_editor(c, user, selected) if making else ""
    return f'''<div class="ph"><h1>Menu costing</h1>
<p>A recipe card costs the dish from the quantity and the unit cost, ex GST. A PLU uses a cost override when one applies today, otherwise the till cost. The suggested price is the current sell only as a comparison: it is the price that holds the target GP, rounded to the nearest 5c or 10c and up when the nearest price would fall short.</p></div>
{alert}{saved}
<p class="board-links"><a class="chip" href="/portal/recipes?new=1">New recipe</a></p>
<section class="board" id="recipes">{listing}</section>
{editor}'''


def _recipe_editor(c, user, recipe):
    lines = recipe_lines(c, recipe["id"]) if recipe else []
    costed = cost_recipe(c, recipe, lines) if recipe else None
    slots = max(len(lines) + 2, 4)
    slots = min(slots, 16)
    fields = []
    for index in range(slots):
        line = lines[index] if index < len(lines) else {}
        fields.append(
            f'<div class="row recipe-line"><label class="f">Ingredient'
            f'<input name="ing_{index}" value="{portal.h(line.get("ingredient") or "")}" maxlength="80"></label>'
            f'<label class="f">PLU<input name="code_{index}" value="{portal.h(line.get("code") or "")}" maxlength="40"></label>'
            f'<label class="f">Qty<input name="qty_{index}" inputmode="decimal" value="{portal.h(_plain(line.get("qty")))}" maxlength="10"></label>'
            f'<label class="f">Unit<input name="unit_{index}" value="{portal.h(line.get("unit_label") or "each")}" maxlength="20"></label>'
            f'<label class="f">Cost ex GST<input name="cost_{index}" inputmode="decimal" value="{portal.h(_plain(line.get("unit_cost_ex")))}" maxlength="10"></label></div>'
        )
    result = ""
    if costed:
        line_rows = []
        for line in costed["lines"]:
            line_rows.append(
                f'<tr><td>{portal.h(line["ingredient"])}</td><td class="num">{_plain(line["qty"])} {portal.h(line.get("unit_label") or "")}</td>'
                f'<td class="num">{portal.money(line["unit"])}</td><td class="num">{portal.money(line["extension"])}</td>'
                f'<td>{portal.h(line["source"])}</td></tr>'
            )
        gap = "A line has no cost, so the dish cost and the suggested price are not shown." if costed["missing"] else ""
        gp_now = _fmt(costed["gp"], "pct")
        result = f'''<section class="board" id="recipe-card"><p class="kicker">This dish</p>
<div class="grid g3">
<div class="board-card"><div class="lbl">Dish cost ex GST</div><b>{portal.money(costed["cost"]) if costed["cost"] is not None else "—"}</b></div>
<div class="board-card"><div class="lbl">GP at {portal.money(costed["sell"])}</div><b>{gp_now}</b><p class="mini">{"Inc GST sell, divided by 1.1." if costed["gst"] else "GST-free. Sell price is ex GST."}</p></div>
<div class="board-card"><div class="lbl">Price for {_fmt(costed["target"] * 100, "pct")} GP</div><b>{portal.money(costed["price"]) if costed["price"] is not None else "—"}</b>
<p class="mini">Nearest {costed["step"]}c, rounded up when needed. The other step is {portal.money(costed["alt"])} at {costed["alt_step"]}c.</p></div>
</div>
<p class="help">{portal.h(gap)}</p>
<div class="tw"><table><thead><tr><th>Ingredient</th><th>Qty</th><th>Unit cost</th><th>Line</th><th>Cost from</th></tr></thead>
<tbody>{"".join(line_rows)}</tbody></table></div></section>'''
    name = recipe["name"] if recipe else ""
    sell = _plain(recipe.get("sell_inc")) if recipe else ""
    target_pct = _plain((Decimal(str(recipe["target_gp"])) * 100) if recipe else Decimal("45"))
    step = str(recipe.get("round_cents") or 10) if recipe else "10"
    gst = "1" if not recipe or recipe.get("gst") else "0"
    plu = recipe.get("plu") or "" if recipe else ""
    notes = recipe.get("notes") or "" if recipe else ""
    rid = str(recipe["id"]) if recipe else ""
    step_5 = " selected" if step == "5" else ""
    step_10 = " selected" if step != "5" else ""
    gst_yes = " selected" if gst == "1" else ""
    gst_no = " selected" if gst != "1" else ""
    delete = ""
    if recipe:
        delete = f'''<form method="post" action="/portal/recipes" data-confirm="Remove this recipe?">
<input type="hidden" name="csrf" value="{portal.h(user["csrf"])}"><input type="hidden" name="action" value="delete_recipe">
<input type="hidden" name="recipe_id" value="{rid}"><button class="btn danger" type="submit">Remove recipe</button></form>'''
    return f'''{result}<section class="card" id="recipe-editor"><h2>{"Edit recipe" if recipe else "New recipe"}</h2>
<form method="post" action="/portal/recipes"><input type="hidden" name="csrf" value="{portal.h(user["csrf"])}">
<input type="hidden" name="action" value="save_recipe"><input type="hidden" name="recipe_id" value="{rid}">
<div class="row"><label class="f">Dish<input name="name" required maxlength="80" value="{portal.h(name)}"></label>
<label class="f">Sell price<input name="sell_inc" inputmode="decimal" value="{portal.h(sell)}" maxlength="10" placeholder="inc GST"></label>
<label class="f">GST<select name="gst"><option value="1"{gst_yes}>Yes, price includes GST</option><option value="0"{gst_no}>GST-free</option></select></label>
<label class="f">Target GP %<input name="target_gp" inputmode="decimal" value="{portal.h(target_pct)}" maxlength="5"></label>
<label class="f">Round to<select name="round_cents"><option value="10"{step_10}>10 cents</option><option value="5"{step_5}>5 cents</option></select></label>
<label class="f">Dish PLU<input name="plu" value="{portal.h(plu)}" maxlength="40" placeholder="optional"></label></div>
<label class="f">Notes<input name="notes" maxlength="400" value="{portal.h(notes)}"></label>
<h3>Ingredients</h3>
<p class="help">Quantity times the cost of one of that unit, ex GST. Leave a row blank to skip it. A PLU replaces a typed cost when the till or an override has one.</p>
{"".join(fields)}
<button class="btn" type="submit">Save recipe</button></form>{delete}</section>'''


def _plain(value):
    if value is None or value == "":
        return ""
    number = Decimal(str(value))
    text = format(number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def save_recipe(c, user, form):
    name = " ".join((form.get("name") or "").split())
    if not name or len(name) > 80:
        raise ValueError("Enter a dish name.")
    portal.reject_sensitive(name, "recipe")
    sell = _num(form.get("sell_inc"), "Sell price", 0, 10000)
    target_pct = _num(form.get("target_gp") or "45", "Target GP", 1, 90, places=1, required=True)
    target = (target_pct / Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    step = 5 if (form.get("round_cents") or "") == "5" else 10
    gst = 0 if form.get("gst") == "0" else 1
    plu = " ".join((form.get("plu") or "").split())[:40]
    notes = " ".join((form.get("notes") or "").split())[:400]
    portal.reject_sensitive(notes, "notes")
    portal.reject_sensitive(plu, "plu")
    if sell is None and plu:
        item = catalog_index(c).get(plu)
        if item and item["sell_inc"] is not None:
            sell = item["sell_inc"]
            gst = 1 if item["gst"] else 0
    lines = []
    for index in range(16):
        ingredient = " ".join((form.get(f"ing_{index}") or "").split())
        if not ingredient:
            continue
        if len(ingredient) > 80:
            raise ValueError("Ingredient names must be 80 characters or less.")
        portal.reject_sensitive(ingredient, "ingredient")
        code = " ".join((form.get(f"code_{index}") or "").split())[:40]
        qty = _num(form.get(f"qty_{index}"), ingredient, Decimal("0.001"), 100000, required=True)
        unit = " ".join((form.get(f"unit_{index}") or "each").split())[:20] or "each"
        cost = _num(form.get(f"cost_{index}"), f"Cost for {ingredient}", 0, 100000)
        lines.append((ingredient, code, qty, unit, cost))
    if not lines:
        raise ValueError("Add at least one ingredient.")
    now = portal.stamp()
    recipe_id = form.get("recipe_id") or ""
    if recipe_id.isdigit():
        current = portal.one(c.execute("SELECT id FROM portal_recipes WHERE id=? AND active=1", (int(recipe_id),)))
        if not current:
            raise ValueError("That recipe was not found.")
        recipe_id = current["id"]
        c.execute(
            """UPDATE portal_recipes SET name=?, sell_inc=?, gst=?, target_gp=?, round_cents=?, plu=?, notes=?, updated_at=?, updated_by=?
               WHERE id=?""",
            (name, None if sell is None else float(sell), gst, float(target), step, plu, notes, now, user["username"], recipe_id),
        )
        c.execute("DELETE FROM portal_recipe_lines WHERE recipe_id=?", (recipe_id,))
    else:
        recipe_id = portal.one(c.execute(
            """INSERT INTO portal_recipes(name,sell_inc,gst,target_gp,round_cents,plu,notes,active,created_at,updated_at,updated_by)
               VALUES(?,?,?,?,?,?,?,1,?,?,?) RETURNING id""",
            (name, None if sell is None else float(sell), gst, float(target), step, plu, notes, now, now, user["username"]),
        ))["id"]
    for index, (ingredient, code, qty, unit, cost) in enumerate(lines):
        c.execute(
            """INSERT INTO portal_recipe_lines(recipe_id,sort_order,ingredient,code,qty,unit_label,unit_cost_ex,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (recipe_id, index, ingredient, code, float(qty), unit, None if cost is None else float(cost), now),
        )
    return recipe_id


def delete_recipe(c, user, form):
    recipe_id = form.get("recipe_id") or ""
    if not recipe_id.isdigit():
        raise ValueError("That recipe was not found.")
    current = portal.one(c.execute("SELECT id FROM portal_recipes WHERE id=? AND active=1", (int(recipe_id),)))
    if not current:
        raise ValueError("That recipe was not found.")
    c.execute(
        "UPDATE portal_recipes SET active=0, updated_at=?, updated_by=? WHERE id=?",
        (portal.stamp(), user["username"], current["id"]),
    )


def page_targets(c, user, query, error=""):
    today = portal.today()
    alert = f'<p class="alert">{portal.h(error)}</p>' if error else ""
    saved = '<p class="oknote">Targets saved.</p>' if (query or {}).get("ok") == "saved" else ""
    fields = []
    history = []
    for scope, scope_label in SCOPES:
        for metric, label, kind, _higher in METRICS:
            current = active_target(c, scope, metric, today)
            fields.append(
                f'<label class="f">{portal.h(scope_label)} {portal.h(label)}'
                f'<input name="{scope}_{metric}" inputmode="decimal" maxlength="12" placeholder="{portal.h(_plain(current) or "not set")}">'
                f'<span class="mini">Now {_fmt(current, kind)}. Blank leaves it.</span></label>'
            )
    for row in portal.rows(c.execute(
        "SELECT * FROM portal_targets ORDER BY effective_from DESC, scope, metric LIMIT 40"
    )):
        history.append(
            f'<li><form method="post" action="/portal/targets">{portal.h(row["effective_from"])} · '
            f'{portal.h(row["scope"])} · {portal.h(METRIC_LABEL.get(row["metric"], row["metric"]))} · {_fmt(row["amount"], METRIC_KIND.get(row["metric"], "money"))}'
            f'<input type="hidden" name="csrf" value="{portal.h(user["csrf"])}">'
            f'<input type="hidden" name="action" value="clear"><input type="hidden" name="scope" value="{portal.h(row["scope"])}">'
            f'<input type="hidden" name="metric" value="{portal.h(row["metric"])}">'
            f'<input type="hidden" name="effective_from" value="{portal.h(row["effective_from"])}">'
            f'<button class="btn ghost sm" type="submit">Remove</button></form></li>'
        )
    week_start = portal.week_monday(today)
    month_start = today.replace(day=1)
    return f'''<div class="ph"><h1>Targets</h1>
<p>Shop sales and kitchen sales are inc GST. Fuel is litres. GP% is the till gross profit on covered shop sales. Wage % is wages including super, plus contracts, over till sales ex GST. A later date replaces the earlier target from that day on. Green is on the right side of the target, amber is within 5%, red is further off. An unfinished week or month is judged on the pace so far.</p></div>
{alert}{saved}
{_metric_card(c, "day", today - timedelta(days=1), today - timedelta(days=1), "Yesterday")}
{_metric_card(c, "week", week_start, week_start + timedelta(days=6), "This week")}
{_metric_card(c, "month", month_start, portal.month_last_day(month_start), "This month")}
<section class="card" id="targets"><h2>Set a target</h2>
<form method="post" action="/portal/targets"><input type="hidden" name="csrf" value="{portal.h(user["csrf"])}">
<input type="hidden" name="action" value="save">
<label class="f">Applies from<input type="date" name="effective_from" value="{today.isoformat()}" required></label>
<div class="roster-grid">{"".join(fields)}</div>
<button class="btn" type="submit">Save targets</button></form></section>
<section class="card" id="target-history"><h2>Saved targets</h2>
<ul class="history">{"".join(history) or "<li>None yet.</li>"}</ul></section>'''


def save_targets(c, user, form):
    try:
        effective = portal.need_date(form.get("effective_from") or "", "Applies from")
    except ValueError:
        raise ValueError("Choose the date these targets apply from.")
    day = date.fromisoformat(effective)
    if day < date(2024, 1, 1) or day > date(2035, 12, 31):
        raise ValueError("Choose a date from 2024 through 2035.")
    wrote = 0
    limits = {
        "shop_sales": (0, 10000000, "Shop sales", 2),
        "kitchen_sales": (0, 10000000, "Kitchen sales", 2),
        "fuel_litres": (0, 10000000, "Fuel litres", 2),
        "gp_pct": (0, 95, "Gross profit %", 1),
        "wage_pct": (0, 100, "Wage %", 1),
    }
    for scope, _label in SCOPES:
        for metric, _name, _kind, _higher in METRICS:
            low, high, label, places = limits[metric]
            amount = _num(form.get(f"{scope}_{metric}"), f"{scope} {label}", low, high, places=places)
            if amount is None:
                continue
            save_target(c, user, scope, metric, effective, amount)
            wrote += 1
    if not wrote:
        raise ValueError("Enter at least one target. Blank fields are left as they are.")
    return wrote


def _explorer_inputs(query, base):
    def pick(name, default, low, high):
        raw = (query or {}).get(name)
        if raw in (None, ""):
            return default, ""
        try:
            number = _num(raw, name, low, high, required=True)
        except ValueError as ex:
            return default, str(ex)
        return number, ""

    volume, vol_err = pick("volume", Decimal("100"), 0, 300)
    price, price_err = pick("price", Decimal("100"), 0, 300)
    hours_default = base["hours"] or Decimal("0")
    litres_default = base["litres"] or Decimal("0")
    hours, hours_err = pick("hours", hours_default, 0, 2000)
    litres, litres_err = pick("litres", litres_default, 0, 10000000)
    gp = None
    gp_err = ""
    raw_gp = (query or {}).get("gp")
    if raw_gp not in (None, ""):
        try:
            gp = _num(raw_gp, "GP %", 0, 90, places=1, required=True)
        except ValueError as ex:
            gp_err = str(ex)
    error = vol_err or price_err or hours_err or litres_err or gp_err
    return {"volume": volume, "price": price, "gp": gp, "hours": hours, "litres": litres}, error


def page_explorer(c, query):
    monday, error = _monday(c, query)
    statement = week_statement(c, monday)
    base = {
        "fuel": statement["fuel_comm"] or Decimal("0"),
        "shop": statement["shop_ex"] or Decimal("0"),
        "kitchen": statement["kitchen_ex"] or Decimal("0"),
        "online": statement["online_ex"],
        "cogs": statement["cogs"] or Decimal("0"),
        "wages": statement["wages"],
        "hours": statement["hours"] or Decimal("0"),
        "other": statement["other"] or Decimal("0"),
        "litres": statement["litres"] or Decimal("0"),
    }
    tweaks, tweak_error = _explorer_inputs(query, base)
    result = what_if(base, tweaks["volume"], tweaks["price"], tweaks["gp"], tweaks["hours"], tweaks["litres"])
    base_net = None
    if base["wages"] is not None:
        base_sales = base["fuel"] + base["shop"] + (base["online"] or Decimal("0"))
        base_net = _cents(base_sales - base["cogs"] - base["wages"] - base["other"])
    alerts = []
    if error:
        alerts.append(f'<p class="alert">{portal.h(error)}</p>')
    if tweak_error:
        alerts.append(f'<p class="alert">{portal.h(tweak_error)}</p>')
    if statement["wages"] is None:
        alerts.append('<p class="callout">A pay rate is missing or there is no wage cost, so the bottom line stays blank. Sales and COGS still move.</p>')

    def attr(amount):
        if amount is None:
            return ""
        return format(_cents(amount), "f")

    net_class = ""
    if result["net"] is not None and base_net is not None:
        if result["net"] > base_net:
            net_class = " ahead"
        elif result["net"] < base_net:
            net_class = " behind"
    gp_value = "" if tweaks["gp"] is None else _plain(tweaks["gp"])
    return f'''<div class="ph"><h1>What-if</h1>
<p>The week of {portal.h(portal.fmt_date(monday.isoformat()))}. Volume moves shop sales, online sales, and invoice COGS. Price moves shop and online sales only. Fuel commission follows the litres, not the board price. Leave GP blank to keep invoice COGS. A GP% replaces that cost with the margin you type, on shop sales. Wage cost follows the hours. Other expenses, including rent, stay as they are. Kitchen is inside shop sales. Nothing is saved.</p></div>
{"".join(alerts)}{week_bar("/portal/explorer", monday)}
<form class="board explorer" id="explorer" method="get" action="/portal/explorer"
 data-fuel="{attr(base["fuel"])}" data-shop="{attr(base["shop"])}" data-kitchen="{attr(base["kitchen"])}"
 data-online="{attr(base["online"])}" data-cogs="{attr(base["cogs"])}" data-wages="{attr(base["wages"])}"
 data-hours="{attr(base["hours"])}" data-other="{attr(base["other"])}" data-litres="{attr(base["litres"])}"
 data-net="{attr(base_net)}">
<input type="hidden" name="week" value="{monday.isoformat()}">
<div class="row">
<label class="f">Sales volume %<input name="volume" type="number" min="0" max="300" step="1" value="{_plain(tweaks["volume"])}"></label>
<label class="f">Shop and online price %<input name="price" type="number" min="0" max="300" step="1" value="{_plain(tweaks["price"])}"></label>
<label class="f">Shop GP %<input name="gp" type="number" min="0" max="90" step="0.1" value="{portal.h(gp_value)}" placeholder="Keep invoices"></label>
<label class="f">Wage hours<input name="hours" type="number" min="0" max="2000" step="0.25" value="{_plain(tweaks["hours"])}"></label>
<label class="f">Fuel litres<input name="litres" type="number" min="0" max="10000000" step="1" value="{_plain(tweaks["litres"])}"></label>
</div>
<button class="btn" type="submit">Apply</button>
<dl class="explorer-out" id="explorer-result">
<div><dt>Fuel commission</dt><dd id="explorer-fuel">{portal.money(result["fuel"])}</dd></div>
<div><dt>Shop sales ex GST</dt><dd id="explorer-shop">{portal.money(result["shop"])}</dd></div>
<div><dt>Kitchen, inside shop</dt><dd id="explorer-kitchen">{portal.money(result["kitchen"])}</dd></div>
<div><dt>Online ex GST</dt><dd id="explorer-online">{portal.money(result["online"]) if result["online"] is not None else "—"}</dd></div>
<div><dt>Total income</dt><dd id="explorer-sales">{portal.money(result["sales"])}</dd></div>
<div><dt>COGS</dt><dd id="explorer-cogs">{portal.money(result["cogs"])}</dd></div>
<div><dt>Wages</dt><dd id="explorer-wages">{portal.money(result["wages"]) if result["wages"] is not None else "—"}</dd></div>
<div><dt>Other</dt><dd id="explorer-other">{portal.money(result["other"])}</dd></div>
<div class="net"><dt>Net</dt><dd id="explorer-net" class="{net_class.strip()}">{portal.money(result["net"]) if result["net"] is not None else "—"}</dd></div>
</dl>
<p class="help" id="explorer-note">{portal.h(result["note"])} This week before the tweak nets {portal.money(base_net)}.</p>
</form>'''


def handle_post(handler, user, form, path):
    """Return True when this path belongs to the owner board."""
    if path == "/portal/targets":
        _post_targets(handler, user, form)
        return True
    if path == "/portal/labour":
        _post_labour(handler, user, form)
        return True
    if path == "/portal/recipes":
        _post_recipes(handler, user, form)
        return True
    return False


def _render(handler, user, title, active, body, code=200, query=None):
    html = portal.layout(title, active, body, user, portal._srv().now(), query)
    portal.send_portal(handler, code, html, user)


def _post_targets(handler, user, form):
    action = form.get("action") or "save"
    c = portal.db()
    try:
        try:
            if action == "clear":
                scope = form.get("scope") or ""
                metric = form.get("metric") or ""
                if scope not in {key for key, _label in SCOPES} or metric not in METRIC_LABEL:
                    raise ValueError("That target was not found.")
                effective = portal.need_date(form.get("effective_from") or "", "date")
                clear_target(c, scope, metric, effective)
            elif action == "save":
                save_targets(c, user, form)
            else:
                raise ValueError("That action is not recognised.")
        except ValueError as ex:
            _render(handler, user, "Targets", "targets", page_targets(c, user, {}, str(ex)), 400)
            return
        c.commit()
    finally:
        c.close()
    handler.redirect("/portal/targets?ok=saved")


def _post_labour(handler, user, form):
    c = portal.db()
    week = form.get("week") or ""
    try:
        try:
            if (form.get("action") or "") != "save_roster":
                raise ValueError("That action is not recognised.")
            monday = save_roster(c, user, form)
            week = monday.isoformat()
        except ValueError as ex:
            query = {"week": week} if re.fullmatch(r"\d{4}-\d{2}-\d{2}", week) else {}
            _render(handler, user, "Labour", "labour", page_labour(c, user, query, str(ex)), 400)
            return
        c.commit()
    finally:
        c.close()
    handler.redirect("/portal/labour?week=" + week + "&ok=saved")


def _post_recipes(handler, user, form):
    c = portal.db()
    try:
        try:
            action = form.get("action") or ""
            if action == "delete_recipe":
                delete_recipe(c, user, form)
                recipe_id = ""
            elif action == "save_recipe":
                recipe_id = str(save_recipe(c, user, form))
            else:
                raise ValueError("That action is not recognised.")
        except ValueError as ex:
            query = {}
            if (form.get("recipe_id") or "").isdigit():
                query["recipe"] = form.get("recipe_id")
            else:
                query["new"] = "1"
            _render(handler, user, "Menu costing", "recipes", page_recipes(c, user, query, str(ex)), 400)
            return
        c.commit()
    finally:
        c.close()
    if recipe_id:
        handler.redirect("/portal/recipes?recipe=" + recipe_id + "&ok=saved")
    else:
        handler.redirect("/portal/recipes?ok=saved")
