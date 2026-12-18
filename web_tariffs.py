"""TermuMeter tariff history and metered import costs."""
import calendar
import re
import sqlite3
from bisect import bisect_right
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

@contextmanager
def connect(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS web_contracts (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS web_prices (
                contract INTEGER REFERENCES web_contracts(id), since TEXT, energy TEXT NOT NULL,
                monthly TEXT NOT NULL, PRIMARY KEY(contract,since))""")
            db.execute("""CREATE TABLE IF NOT EXISTS web_assignments (
                meter INTEGER REFERENCES meters(id) ON DELETE CASCADE, since TEXT,
                contract INTEGER NOT NULL REFERENCES web_contracts(id), PRIMARY KEY(meter,since))""")
            yield db
    finally:
        db.close()

def amount(text):
    text = text.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,6})?", text):
        raise ValueError
    return str(Decimal(text))

def save(db, mid, form):
    since = date.fromisoformat(form["since"]).isoformat()
    action = form["action"]
    if action in ("create", "price"):
        energy, monthly = amount(form["energy"]), amount(form["monthly"])
    if action == "create":
        name = form["name"].strip()
        if not 1 <= len(name) <= 100:
            raise ValueError
        cid = db.execute("INSERT INTO web_contracts(name) VALUES(?)",(name,)).lastrowid
    else:
        cid = int(form["contract"])
        if not db.execute("SELECT 1 FROM web_contracts WHERE id=?", (cid,)).fetchone():
            raise ValueError
    if action in ("create", "price"):
        db.execute("INSERT INTO web_prices VALUES(?,?,?,?)", (cid,since,energy,monthly))
    if action in ("create", "assign"):
        db.execute("INSERT INTO web_assignments VALUES(?,?,?)", (mid,since,cid))
    if action not in ("create","assign","price"):
        raise ValueError

def schedule(db, mid):
    assignments = list(db.execute("SELECT since,contract FROM web_assignments WHERE meter=? ORDER BY since",(mid,)))
    prices = list(db.execute("""SELECT since,contract,energy,monthly FROM web_prices WHERE contract IN
        (SELECT contract FROM web_assignments WHERE meter=?) ORDER BY since""",(mid,)))
    changes = sorted({r[0] for r in assignments + prices})
    result = {}
    active = None
    assigned = dict(assignments)
    rates = {}
    by_date = {}
    for day,cid,energy,monthly in prices:
        by_date.setdefault(day, []).append((cid,Decimal(energy),Decimal(monthly)))
    for day in changes:
        active = assigned.get(day,active)
        for cid,energy,monthly in by_date.get(day,[]):
            rates[cid] = energy,monthly
        if active in rates:
            result[datetime.fromisoformat(day)] = rates[active]
        elif active is not None:
            result[datetime.fromisoformat(day)] = None
    return result

def costs(points, rates):
    if len(points) < 2:
        return None, None
    changes = sorted(rates)
    energy = base = Decimal(0)
    for first,last in zip(points,points[1:]):
        start,end = first[0],last[0]
        delta = last[1] - first[1]
        if end <= start or delta < 0:
            return None,None
        prices = set()
        index = bisect_right(changes,start)
        while start < end:
            rate = rates[changes[index-1]] if index else None
            if rate is None:
                return None,None
            days = calendar.monthrange(start.year,start.month)[1]
            following = datetime.combine(start.date().replace(day=days) + timedelta(days=1), datetime.min.time())
            stop = min(end,following,changes[index] if index < len(changes) else end)
            prices.add(rate[0])
            base += rate[1] * Decimal(str((stop-start).total_seconds())) / (days*86400)
            start = stop
            index = bisect_right(changes,start)
        if delta and len(prices) > 1:
            energy = None
        elif energy is not None:
            energy += delta * next(iter(prices))
    return energy,base

def money(value, german):
    if value is None:
        return "—"
    text = str(value.quantize(Decimal(".01"),rounding=ROUND_HALF_UP))
    return (text.replace(".", ",") if german else text) + " €"
