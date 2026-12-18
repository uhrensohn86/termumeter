#!/usr/bin/env python3
"""TermuMeter local web interface for readings, meter names and analysis."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import html
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import meter as core
import web_tariffs as tariffs
import ha_sync

BASE_DIR = Path(__file__).resolve().parent
ASSET_DIR = BASE_DIR / "web_assets"
HOST = "::1"
PORT = 8080
WEB_VERSION = "web-0.2.0-beta.1"
REGISTER_CANDIDATES = (
    ("1.8.0", "Gesamtbezug", "Total import"),
    ("1.8.1", "Bezug Tarif 1", "Import tariff 1"),
    ("1.8.2", "Bezug Tarif 2", "Import tariff 2"),
    ("1.8.3", "Bezug Tarif 3", "Import tariff 3"),
    ("1.8.4", "Bezug Tarif 4", "Import tariff 4"),
    ("2.8.0", "Gesamteinspeisung", "Total export"),
    ("2.8.1", "Einspeisung Tarif 1", "Export tariff 1"),
    ("2.8.2", "Einspeisung Tarif 2", "Export tariff 2"),
    ("2.8.3", "Einspeisung Tarif 3", "Export tariff 3"),
    ("2.8.4", "Einspeisung Tarif 4", "Export tariff 4"),
)

DB_FILE = BASE_DIR / "data" / "meter-reader.db"
_CACHE_SIGNATURE = None
_POINT_CACHE = {}
_ACTUAL_POINT_CACHE = {}
_REGISTER_CACHE = {}
_CONSUMPTION_CACHE_READY = set()
_CACHE_LOCK = threading.RLock()

# Browser-triggered live reading. The stable protocol implementation remains in
# meter.py; the Web UI only starts its existing non-interactive --read command.
_ACTION_TOKEN = secrets.token_urlsafe(32)
_READ_LOCK = threading.RLock()
_READ_PROCESS = None
_READ_STATE = {
    "job_id": 0,
    "state": "idle",
    "progress": 0,
    "message": "",
    "started_at": None,
    "finished_at": None,
    "meter_id": None,
    "reading_id": None,
    "read_at": None,
    "value": None,
    "protocol": None,
}


def _read_state_copy():
    with _READ_LOCK:
        return dict(_READ_STATE)


def _set_read_state(**changes):
    with _READ_LOCK:
        _READ_STATE.update(changes)


def _max_reading_id():
    if not DB_FILE.exists():
        return 0
    try:
        uri = f"{DB_FILE.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as db:
            row = db.execute("SELECT COALESCE(MAX(id), 0) FROM readings").fetchone()
            return int(row[0] or 0)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return 0


def _newest_reading_after(previous_id):
    if not DB_FILE.exists():
        return None
    try:
        uri = f"{DB_FILE.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT id, meter_id, read_at, protocol FROM readings "
                "WHERE id > ? ORDER BY id DESC LIMIT 1",
                (int(previous_id),),
            ).fetchone()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def _progress_from_line(line):
    """Translate existing terminal output into a compact browser status."""
    text = line.strip()
    low = text.lower()
    if not text:
        return None

    # Native IEC reader already emits numbered progress steps [1]..[11].
    match = re.search(r"\[(\d{1,2})\]", text)
    if match:
        step = max(1, min(11, int(match.group(1))))
        progress = 35 + round(step / 11 * 55)
        return progress, tr(f"IEC-Auslesung · Schritt {step}/11", f"IEC reading · step {step}/11")

    checks = (
        (("usb-geraet", "usb device"), 10, tr("USB-Lesekopf verbunden", "USB reader connected")),
        (("pruefe passiv auf sml", "checking passively for sml", "passive sml"), 18, tr("Prüfe SML", "Checking SML")),
        (("kein sml erkannt", "no sml detected"), 30, tr("Kein SML · versuche IEC 62056-21", "No SML · trying IEC 62056-21")),
        (("protokoll erkannt: sml", "protocol detected: sml"), 82, tr("SML erkannt · Telegramm wird geprüft", "SML detected · validating telegram")),
        (("protokoll erkannt: iec", "protocol detected: iec"), 88, tr("IEC 62056-21 erkannt · Telegramm wird geprüft", "IEC 62056-21 detected · validating telegram")),
        (("neuer zaehler erkannt", "new meter detected"), 93, tr("Neuer Zähler erkannt · wird lokal angelegt", "New meter detected · creating local entry")),
        (("gespeichert als", "saved as"), 97, tr("Zähler zugeordnet · Auslesung wird gespeichert", "Meter assigned · saving reading")),
        (("neue zaehlerauslesung", "new meter reading"), 5, tr("Auslesung wird vorbereitet", "Preparing reading")),
    )
    for terms, progress, label in checks:
        if any(term in low for term in terms):
            return progress, label
    return None


def _run_read_job(job_id, previous_reading_id):
    global _READ_PROCESS
    command = [sys.executable, "-u", str(BASE_DIR / "meter.py"), "--read"]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        with _READ_LOCK:
            if _READ_STATE.get("job_id") != job_id:
                proc.terminate()
                return
            _READ_PROCESS = proc

        if proc.stdout is not None:
            for line in proc.stdout:
                # USB output can include identifiers and readings. Keep it out of web.log.
                update = _progress_from_line(line)
                if update:
                    _set_read_state(progress=update[0], message=update[1])

        returncode = proc.wait()
        if returncode != 0:
            _set_read_state(
                state="error",
                progress=100,
                message=tr(
                    "Auslesung fehlgeschlagen. Details stehen im Termux-Fenster.",
                    "Reading failed. Details are available in the Termux window.",
                ),
                finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            return

        row = _newest_reading_after(previous_reading_id)
        result = {
            "state": "done",
            "progress": 100,
            "message": tr("Auslesung erfolgreich gespeichert", "Reading saved successfully"),
            "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if row is not None:
            rid = int(row["id"])
            mid = int(row["meter_id"])
            try:
                reading = core.get_reading(rid)
                value = core.stored_energy_kwh(reading, "1.8.0")
            except Exception:
                value = None
            result.update(
                reading_id=rid,
                meter_id=mid,
                read_at=row["read_at"],
                protocol=row["protocol"],
                value=(f"{Decimal(value):.3f} kWh" if value is not None else None),
            )
        _set_read_state(**result)
        ensure_cache_fresh()
    except Exception as exc:
        print(f"[read] start failed: {type(exc).__name__}: {exc}")
        _set_read_state(
            state="error",
            progress=100,
            message=tr("Auslesung konnte nicht gestartet werden", "Reading could not be started") + f": {type(exc).__name__}",
            finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
    finally:
        with _READ_LOCK:
            _READ_PROCESS = None


def start_read_job():
    with _READ_LOCK:
        if _READ_STATE.get("state") == "running":
            return False, dict(_READ_STATE)
        job_id = int(_READ_STATE.get("job_id") or 0) + 1
        previous = _max_reading_id()
        _READ_STATE.update(
            job_id=job_id,
            state="running",
            progress=2,
            message=tr("Auslesung wird gestartet …", "Starting reading …"),
            started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            finished_at=None,
            meter_id=None,
            reading_id=None,
            read_at=None,
            value=None,
            protocol=None,
        )
        thread = threading.Thread(
            target=_run_read_job,
            args=(job_id, previous),
            name=f"termumeter-read-{job_id}",
            daemon=True,
        )
        thread.start()
        return True, dict(_READ_STATE)


def stop_active_read():
    with _READ_LOCK:
        proc = _READ_PROCESS
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def data_signature():
    """Invalidate caches when SQLite or its WAL changes."""
    parts = []
    for path in (DB_FILE, Path(str(DB_FILE) + "-wal")):
        try:
            st = path.stat()
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append((0, 0))
    return tuple(parts)


def ensure_cache_fresh():
    global _CACHE_SIGNATURE
    sig = data_signature()
    if sig != _CACHE_SIGNATURE:
        with _CACHE_LOCK:
            _POINT_CACHE.clear()
            _ACTUAL_POINT_CACHE.clear()
            _REGISTER_CACHE.clear()
            _CONSUMPTION_CACHE_READY.clear()
            _CACHE_SIGNATURE = sig


def cached_actual_points(meter_id, code="1.8.0"):
    ensure_cache_fresh()
    key = (int(meter_id), code)
    if key not in _ACTUAL_POINT_CACHE:
        try:
            _ACTUAL_POINT_CACHE[key] = list(core.analysis_points(meter_id, code, None, None))
        except Exception:
            _ACTUAL_POINT_CACHE[key] = []
    return _ACTUAL_POINT_CACHE[key]


def cached_combined_points(meter_id, code):
    ensure_cache_fresh()
    key = (int(meter_id), code)
    if key not in _POINT_CACHE:
        warm_consumption_cache(meter_id)
    return _POINT_CACHE.get(key, [])


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def row_get(row, key, default=None):
    if row is None:
        return default
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def language() -> str:
    try:
        value = core.load_settings().get("language", "en")
    except Exception:
        value = "en"
    return value if value in ("de", "en") else "en"


def tr(de: str, en: str) -> str:
    return de if language() == "de" else en


def naive_time(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def fmt_time(value, seconds=False):
    dt = naive_time(value)
    if dt is None:
        return "—"
    return dt.strftime("%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M")


def fmt_kwh(value, decimals=3):
    if value is None:
        return "—"
    try:
        return f"{Decimal(value):.{decimals}f} kWh"
    except Exception:
        return "—"


def meter_name(meter):
    return row_get(meter, "name") or f"Meter {row_get(meter, 'id', '?')}"


def meter_number(meter):
    try:
        return core.meter_display_number(meter)
    except Exception:
        return row_get(meter, "meter_uid") or row_get(meter, "identification") or "—"


def meter_protocol(meter, reading=None):
    return (
        row_get(reading, "protocol")
        or row_get(meter, "protocol")
        or tr("unbekannt", "unknown")
    )


def valid_text(reading):
    if reading is None:
        return "—"
    valid = bool(row_get(reading, "bcc_valid", False))
    proto = str(row_get(reading, "protocol", "")).lower()
    if not valid:
        return "—"
    if proto == "iec_mode_d":
        return tr("Parität OK", "Parity OK")
    return "CRC OK" if proto == "sml" else "BCC OK"


def all_meters():
    try:
        return list(core.list_meters())
    except Exception:
        return []


def select_meter(requested=None):
    meters = all_meters()
    if not meters:
        return None
    if requested is not None:
        try:
            mid = int(requested)
        except (TypeError, ValueError):
            mid = None
        if mid is not None:
            try:
                meter = core.get_meter_by_id(mid)
            except Exception:
                meter = None
            if meter is not None:
                return meter
    return meters[0]


def latest_reading(meter_id):
    try:
        return core.get_last_reading(meter_id)
    except Exception:
        return None


def recent_readings(meter_id, limit=30):
    try:
        return list(core.get_history(meter_id=meter_id, limit=limit))
    except Exception:
        return []


def actual_comparison(meter_id):
    points = cached_actual_points(meter_id, "1.8.0")
    if len(points) < 2:
        return None
    previous, current = points[-2], points[-1]
    delta = current[1] - previous[1]
    if delta < 0:
        return None
    return previous[0], current[0], delta


def _analysis_meta(source, when, reading=None, source_reading=None):
    meta = {"read_at": when.isoformat(), "_analysis_source": source}
    if reading is not None:
        rid = row_get(reading, "id")
        if rid is not None:
            meta["_reading_id"] = rid
        stored_time = row_get(reading, "read_at")
        if stored_time:
            meta["read_at"] = stored_time
    if source_reading is not None:
        rid = row_get(source_reading, "id")
        if rid is not None:
            meta["_source_reading_id"] = rid
    return meta


def warm_consumption_cache(meter_id):
    """Build all energy-register point series in one SQLite/history pass.

    The released core helpers intentionally favor clarity and call get_history()
    per register. That is fine in the terminal, but expensive for a web page
    where users switch registers rapidly. The Web UI therefore decodes every
    stored reading once, then derives all 1.8.x/2.8.x series from that snapshot.
    Nothing is written to SQLite.
    """
    ensure_cache_fresh()
    mid = int(meter_id)
    with _CACHE_LOCK:
        if mid in _CONSUMPTION_CACHE_READY:
            return

        try:
            readings = list(core.get_history(meter_id=mid, limit=1000000))
        except Exception:
            readings = []

        actual = {code: [] for code, _de, _en in REGISTER_CANDIDATES}
        historical = {}
        historical_source = None

        for reading in readings:
            if not row_get(reading, "bcc_valid", False):
                continue
            try:
                vals = core.decode_values(reading)
            except Exception:
                continue

            when = naive_time(row_get(reading, "read_at"))
            if when is not None:
                for code, _de, _en in REGISTER_CANDIDATES:
                    try:
                        entry = core.get_stored_entry(vals, code)
                        value = core._historical_energy_kwh(entry)
                    except Exception:
                        value = None
                    if value is not None:
                        actual[code].append(
                            (when, value, _analysis_meta("reading", when, reading=reading))
                        )

            # Historical monthly registers come from the newest valid reading
            # that contains them. get_history() is newest-first, so stop looking
            # for a source after the first hit while continuing to collect actual
            # TermuMeter readings from older rows.
            if historical_source is None:
                candidate = {}
                for code, _de, _en in REGISTER_CANDIDATES:
                    try:
                        points = core.historical_register_points(vals, code)
                    except Exception:
                        points = []
                    if points:
                        candidate[code] = points
                if candidate:
                    historical_source = reading
                    historical = candidate

        available = []
        source_time = naive_time(row_get(historical_source, "read_at")) if historical_source is not None else None

        for code, de, en in REGISTER_CANDIDATES:
            actual_points = actual[code]
            actual_points.sort(key=lambda item: (item[0], item[2].get("_reading_id", 0)))
            _ACTUAL_POINT_CACHE[(mid, code)] = actual_points

            combined = list(actual_points)
            for point in historical.get(code, []):
                wall = naive_time(point.get("date"))
                value = point.get("value")
                if wall is None or value is None:
                    continue
                if source_time is not None and wall > source_time:
                    continue
                combined.append(
                    (wall, value, _analysis_meta("monthly", wall, source_reading=historical_source))
                )

            combined.sort(key=lambda item: item[0])
            unique = {}
            for point in combined:
                existing = unique.get(point[0])
                if existing is None:
                    unique[point[0]] = point
                elif (
                    point[2].get("_analysis_source") == "reading"
                    and existing[2].get("_analysis_source") != "reading"
                ):
                    unique[point[0]] = point
            points = sorted(unique.values(), key=lambda item: item[0])
            _POINT_CACHE[(mid, code)] = points

            if actual_points or historical.get(code):
                available.append((code, de, en, 1))

        if not available:
            available = [("1.8.0", "Gesamtbezug", "Total import", 0)]
        _REGISTER_CACHE[mid] = available
        _CONSUMPTION_CACHE_READY.add(mid)


def available_registers(meter_id):
    """Return cached energy registers; build all series together on first use."""
    ensure_cache_fresh()
    mid = int(meter_id)
    if mid not in _REGISTER_CACHE:
        warm_consumption_cache(mid)
    return _REGISTER_CACHE.get(mid, [("1.8.0", "Gesamtbezug", "Total import", 0)])


def calendar_bounds(period):
    try:
        if re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", period):
            start = datetime.fromisoformat(period + "-01")
            return start, (start + timedelta(days=32)).replace(day=1)
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]{4}-[0-9]{2}-[0-9]{2}", period):
            first, last = map(datetime.fromisoformat, period.split("/"))
            if last >= first:
                return first, last + timedelta(days=1)
    except (ValueError, OverflowError):
        pass
    return None


def monthly_tiles(mid, code, points, rates, shared):
    if not points:
        return f'<p>{esc(tr("Noch keine Messwerte.", "No readings yet."))}</p>'
    stamps = [point[0] for point in points]
    cursor = stamps[0].replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = []
    german = language() == "de"
    names = ("Januar Februar März April Mai Juni Juli August September Oktober November Dezember"
             if german else "January February March April May June July August September October November December").split()
    show_cost = code == "1.8.0"
    while cursor < stamps[-1] or not rows:
        following = (cursor + timedelta(days=32)).replace(day=1)
        part = points[bisect_left(stamps,cursor):bisect_right(stamps,following)]
        label = f"{names[cursor.month-1]} {cursor.year}"
        href = "/consumption?" + urlencode({"id":mid,"code":code,"period":cursor.strftime("%Y-%m")})
        delta = None
        value = "—"
        cost = None
        note = ""
        if len(part) >= 2:
            if all(right[1] >= left[1] for left,right in zip(part,part[1:])):
                delta = part[-1][1]-part[0][1]
                value = fmt_kwh(delta)
                if german:
                    value = value.replace(".", ",")
                if show_cost:
                    energy,base = tariffs.costs(part,rates)
                    if energy is not None:
                        cost = energy if shared else energy + base
            if part[0][0] != cursor or part[-1][0] != following:
                note = tr("Teilmonat","Partial month")
        else:
            note = tr("Messwerte fehlen","Missing readings")
        rows.append((cursor, label, href, delta, value, cost, note))
        cursor = following
    body = monthly_chart(rows[-12:])
    year = None
    for month, label, href, delta, value, cost, note in reversed(rows):
        if month.year != year:
            if year is not None:
                body += '</div></details>'
            expanded = ' open' if year is None else ''
            year = month.year
            body += f'<details class="month-year"{expanded}><summary>{year}</summary><div class="tile-labels"><span>{tr("Monat","Month")}</span><span>kWh</span><span>{tr("Kosten","Cost") if show_cost else ""}</span></div><div class="tile-grid">'
        price = f'<span>{tariffs.money(cost,german)}</span>' if show_cost else ""
        status = f'<small>{esc(note)}</small>' if note else ""
        body += f'''<a class="month-tile" href="{esc(href)}"><strong>{esc(names[month.month-1])}{status}</strong>
<b>{esc(value.removesuffix(" kWh"))}</b>{price}</a>'''
    body += '</div></details>'
    if show_cost:
        body += '<small>'+tr("Kosten ohne geteilten Grundpreis","Costs exclude shared base charge")+'</small>' if shared else '<small>'+tr("Kosten inkl. anteiligem Grundpreis","Costs include prorated base charge")+'</small>'
    return body


def monthly_chart(rows):
    peak = max((r[3] for r in rows if r[3] is not None), default=0)
    maximum = float(peak) or 1
    marks = []
    previous = None
    step = 300 / max(1,len(rows)-1)
    for i,(month,label,href,delta,value,cost,note) in enumerate(rows):
        x = 50 + i * step
        if delta is None:
            previous = None
        else:
            y = 154 - float(delta) / maximum * 126
            if previous is not None:
                px,py = previous
                dashed = ' stroke-dasharray="4 4"' if note or rows[i-1][-1] else ''
                marks.append(f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{x:.1f}" y2="{y:.1f}" stroke="var(--accent)" stroke-width="2.5"{dashed}/>')
            previous = x,y
            marks.append(f'<a href="{esc(href)}"><title>{esc(label)} · {esc(value)} {esc(note)}</title><circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="var(--accent)" /></a>')
        if i % 3 == 0 or i == len(rows)-1:
            marks.append(f'<text x="{x:.1f}" y="176" text-anchor="middle">{month:%m/%y}</text>')
    grid = []
    for i in range(3):
        y = 154 - i * 63
        grid.append(f'<line x1="48" y1="{y}" x2="354" y2="{y}" class="gridline"/><text x="43" y="{y+4}" text-anchor="end">{maximum*i/2:.1f}</text>')
    title = tr("Monatsverbrauch","Monthly consumption") + " · kWh"
    return f'''<section class="monthly-plot"><header><h2>{title}</h2><small>{rows[0][0]:%m/%Y} – {rows[-1][0]:%m/%Y}</small></header>
<div class="chart-wrap"><svg viewBox="0 0 364 185" role="img" aria-label="{esc(title)}">{"".join(grid)}{"".join(marks)}</svg></div></section>'''


def billing_filters(mid, code, period):
    hidden = f'<input type="hidden" name="id" value="{mid}"><input type="hidden" name="code" value="{esc(code)}">'
    dates = period.split("/") if "/" in period else ["",""]
    return f'''<details class="detail-card"><summary>{esc(tr("Eigener Abrechnungszeitraum","Custom billing period"))}</summary>
<form class="name-form tariff-form" method="get">{hidden}
<label>{esc(tr("Von","From"))}<input type="date" required name="from" value="{esc(dates[0])}"></label>
<label>{esc(tr("Bis einschließlich","Through"))}<input type="date" required name="to" value="{esc(dates[1])}"></label>
<button class="read-button">{esc(tr("Anzeigen","Apply"))}</button></form></details>'''


def period_bounds(points, period):
    bounds = calendar_bounds(period)
    if bounds:
        return bounds
    if not points:
        return None, None
    end = points[-1][0]
    if period == "30d":
        return end - timedelta(days=30), end
    if period == "90d":
        return end - timedelta(days=90), end
    if period == "365d":
        return end - timedelta(days=365), end
    return None, end


def consumption_result(meter_id, code, period):
    """Filter cached combined points locally; no repeated DB scans on period change."""
    all_points = cached_combined_points(meter_id, code)
    start, end = period_bounds(all_points, period)
    points = []
    for point in all_points:
        when = point[0]
        if start is not None and when < start:
            continue
        if end is not None and when > end:
            continue
        points.append(point)
    if len(points) < 2:
        return {"points": points, "delta": None}
    delta = points[-1][1] - points[0][1]
    if delta < 0:
        delta = None
    return {
        "points": points,
        "first": points[0],
        "last": points[-1],
        "delta": delta,
    }


def source_label(meta):
    source = meta.get("_analysis_source") if isinstance(meta, dict) else None
    if source == "monthly":
        return tr("Monatsvorwert", "Monthly history")
    return tr("Auslesung", "Reading")


def nav(active, meter_id=None):
    suffix = f"?{urlencode({'id': meter_id})}" if meter_id is not None else ""
    items = [
        ("dashboard", "/" + suffix, tr("Übersicht", "Dashboard")),

        ("consumption", "/consumption" + suffix, tr("Verbrauch", "Consumption")),
        ("readings", "/readings" + suffix, tr("Auslesungen", "Readings")),
    ]
    icons = {'dashboard': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>', 'consumption': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M3 3v18h18M8 16v-4M13 16V8M18 16V5"/></svg>', 'readings': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><rect x="5" y="3" width="14" height="18" rx="2"/><path d="M8 7h8M8 11h8M8 15h5"/></svg>'}
    links = []
    for key, href, label in items:
        selected = key == active or (key == "dashboard" and active == "meters")
        cls = "nav-item dock-item active" if selected else "nav-item dock-item"
        current = ' aria-current="page"' if selected else ''
        links.append(f'<a class="{cls}" href="{esc(href)}"{current}>{icons[key]}<span>{esc(label)}</span></a>')
    return '<nav class="bottom-nav shared-dock" aria-label="Navigation">' + "".join(links) + "</nav>"


def page(title, body, active="dashboard", meter_id=None):
    lang = language()
    return f"""<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#101317">
<meta name="termumeter-action-token" content="{esc(_ACTION_TOKEN)}">
<title>{esc(title)} · TermuMeter</title>
<link rel="stylesheet" href="/static/style.css?v={WEB_VERSION}">
<script src="/static/app.js?v={WEB_VERSION}" defer></script>
</head>
<body>
<div class="app-shell">
{body}
<footer>TermuMeter {esc(core.APP_VERSION)} · {WEB_VERSION} · localhost</footer>
</div>
{nav(active, meter_id)}
</body>
</html>"""


def topbar(title, subtitle=None, badge=None):
    sub = f'<div class="subtitle">{esc(subtitle)}</div>' if subtitle else ""
    badge_html = f'<span class="badge">{esc(badge)}</span>' if badge else ""
    return f'<header class="topbar"><div><h1>{esc(title)}</h1>{sub}</div>{badge_html}</header>'


def meter_switcher(current, path, extra=None):
    meters = all_meters()
    if len(meters) <= 1:
        return ""
    options = []
    cid = row_get(current, "id")
    for m in meters:
        mid = row_get(m, "id")
        selected = " selected" if mid == cid else ""
        options.append(f'<option value="{mid}"{selected}>{esc(meter_name(m))}</option>')
    hidden = ""
    for key, value in (extra or {}).items():
        hidden += f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">'
    return f'''<form class="meter-switch" action="{esc(path)}" method="get" data-autosubmit>
{hidden}<label>{esc(tr("Zähler", "Meter"))}<select name="id">{"".join(options)}</select></label></form>'''


def read_panel():
    return f'''<section class="read-panel slim-read" data-read-panel>
<button class="read-button" type="button" data-read-start data-label-idle="{esc(tr("Zähler auslesen", "Read meter"))}" data-label-running="{esc(tr("Auslesung läuft …", "Reading …"))}">{esc(tr("Zähler auslesen", "Read meter"))}</button>
<div class="read-progress" data-read-progress hidden data-starting="{esc(tr("Auslesung wird gestartet …", "Starting reading …"))}" data-server-error="{esc(tr("Server nicht erreichbar.", "Server unavailable."))}" data-check-termux="{esc(tr("Bitte Termux-Ausgabe prüfen.", "Check the Termux output."))}" data-check-server="{esc(tr("Bitte Webserver in Termux prüfen.", "Check the Web server in Termux."))}" data-name-label="{esc(tr('Zähler benennen', 'Name meter'))}" data-refresh="{esc(tr("Dashboard aktualisieren", "Refresh dashboard"))}">
<div class="read-progress-head"><span data-read-message>{esc(tr("Bereit", "Ready"))}</span><strong data-read-percent>0%</strong></div>
<div class="progress-track"><div class="progress-bar" data-read-bar></div></div>
<div class="read-result" data-read-result></div>
</div>
</section>'''


def dashboard(meter):
    if meter is None:
        body = topbar("TermuMeter", tr("Lokale Zählerauswertung", "Local meter analysis"), tr("nur lokal", "local only"))
        body += f'<section class="empty-card">{esc(tr("Noch keine Zähler gespeichert.", "No meters stored yet."))}</section>'
        return page("TermuMeter", body + read_panel())

    mid = row_get(meter, "id")
    latest = latest_reading(mid)
    current = core.stored_energy_kwh(latest, "1.8.0") if latest is not None else None
    export = core.stored_energy_kwh(latest, "2.8.0") if latest is not None else None
    comparison = actual_comparison(mid)

    body = topbar("TermuMeter", tr("Lokales Energie-Dashboard", "Local energy dashboard"), tr("nur lokal", "local only"))
    body += meter_switcher(meter, "/meter/overview")
    body += f'''<section class="hero-card">
<div class="meter-heading"><span class="eyebrow">{esc(meter_name(meter))}</span>
<a class="meter-edit" href="/meter/name?id={mid}" aria-label="{esc(tr("Zählernamen ändern","Edit meter name"))}" title="{esc(tr("Zählernamen ändern","Edit meter name"))}">
<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" aria-hidden="true"><path d="m4 16-1 5 5-1L20 8l-4-4zM13.5 6.5l4 4"/></svg></a></div>
<div class="hero-value">{esc(fmt_kwh(current))}</div>
<div class="hero-label">1.8.0 · {esc(tr("aktueller Gesamtbezug", "current total import"))}</div>
<div class="meta-row"><span>{esc(meter_protocol(meter, latest))}</span><span>{esc(fmt_time(row_get(latest, "read_at")))}</span></div>
</section>'''

    body += read_panel()

    cards = [
        (tr("Letzte Auslesung", "Latest reading"), fmt_time(row_get(latest, "read_at")), valid_text(latest)),
        (tr("Einspeisung", "Export"), fmt_kwh(export), "2.8.0"),
    ]
    if comparison:
        previous, current_time, delta = comparison
        cards.insert(0, (tr("Seit letzter Auslesung", "Since previous reading"), fmt_kwh(delta), fmt_time(previous)))
    body += '<section class="stat-grid">' + "".join(
        f'<article class="stat-card"><div class="stat-label">{esc(label)}</div><div class="stat-value">{esc(value)}</div><div class="stat-note">{esc(note)}</div></article>'
        for label, value, note in cards
    ) + '</section>'

    body += f'''<section class="section-head"><div><div class="eyebrow">{esc(tr("Schnellzugriff", "Quick access"))}</div><h2>{esc(tr("Auswertung", "Analysis"))}</h2></div></section>
<section class="action-grid">
<a class="action-card" href="/tariff?id={mid}"><b>{esc(tr("Stromtarif", "Electricity tariff"))}</b><span>{esc(tr("Vertrag und Preise verwalten", "Manage contract and prices"))}</span></a>
<a class="action-card" href="/consumption?id={mid}"><b>{esc(tr("Verbrauch", "Consumption"))}</b><span>{esc(tr("Auslesungen + Monatsvorwerte", "Readings + monthly history"))}</span></a>
<a class="action-card" href="/readings?id={mid}"><b>{esc(tr("Auslesungen", "Readings"))}</b><span>{esc(tr("Gespeicherte Messungen ansehen", "Browse stored readings"))}</span></a>
<a class="action-card" href="/meter?id={mid}"><b>{esc(tr("Technische Details", "Technical details"))}</b><span>{esc(tr("OBIS, Protokoll und Prüfsumme", "OBIS, protocol and validation"))}</span></a>
</section>'''
    return page("TermuMeter", body, "dashboard", mid)


def meters_page(selected, overview=False):
    meters = all_meters()
    body = topbar(tr("Zähler", "Meters"), tr("Gespeicherte Zähler", "Stored meters"))
    if overview:
        body = '<header class="home-head"><h1>'+tr("Meine Zähler","My meters")+'</h1>'+read_panel()+'</header>'
    cards = []
    for m in meters:
        mid = row_get(m, "id")
        latest = latest_reading(mid)
        current = core.stored_energy_kwh(latest, "1.8.0") if latest is not None else None
        reading_count = row_get(m, "reading_count", 0) or 0
        if overview:
            value = fmt_kwh(current)
            if language() == "de":
                value = value.replace(".", ",")
            cards.append(f'''<a class="overview-meter" href="/meter/overview?id={mid}">
<span class="electric-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M8 3v5m8-5v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v5"/></svg></span><strong>{esc(meter_name(m))}</strong><span aria-hidden="true">›</span>
<div class="meter-facts"><div><small>{tr("Zählerstand","Reading")}</small><b>{esc(value)}</b></div>
<div><small>{tr("Zählernummer","Meter number")}</small><b>{esc(meter_number(m))}</b></div></div>
<small class="meter-updated">{tr("Letzter Stand","Last updated")} · {esc(fmt_time(row_get(latest,"read_at")))}</small></a>''')
            continue
        cards.append(f'''<a class="meter-card" href="/meter/overview?id={mid}">
<div class="meter-card-top"><div><div class="name">{esc(meter_name(m))}</div><div class="muted">{esc(meter_number(m))}</div></div><span class="protocol-pill">{esc(meter_protocol(m, latest))}</span></div>
<div class="meter-kwh">{esc(fmt_kwh(current))}</div>
<div class="meter-meta"><span>{reading_count} {esc(tr("Auslesungen", "readings"))}</span><span>{esc(fmt_time(row_get(latest, "read_at")))}</span></div>
</a>''')
    body += '<section class="card-list">' + ("".join(cards) if cards else f'<div class="empty-card">{esc(tr("Keine Zähler gespeichert.", "No meters stored."))}</div>') + '</section>'
    if overview:
        body += ha_sync.panel(_ACTION_TOKEN)
        return page("TermuMeter", body, "dashboard", row_get(selected, "id"))
    return page(tr("Zähler", "Meters"), body, "meters", row_get(selected, "id") if selected else None)


def chart_svg(points):
    if len(points) < 2:
        return f'<div class="chart-empty">{esc(tr("Zu wenige Werte für ein Diagramm.", "Not enough values for a chart."))}</div>'
    width, height = 400, 258
    pad_l, pad_r, pad_t, pad_b = 54, 16, 26, 32
    vals = [float(p[1]) for p in points]
    min_v, max_v = min(vals), max(vals)
    if max_v == min_v:
        max_v += 1.0
    times = [p[0].timestamp() for p in points]
    min_t, max_t = min(times), max(times)
    if max_t == min_t:
        max_t += 1.0

    def xy(point):
        t, v, _ = point
        x = pad_l + (t.timestamp() - min_t) / (max_t - min_t) * (width - pad_l - pad_r)
        y = pad_t + (max_v - float(v)) / (max_v - min_v) * (height - pad_t - pad_b)
        return x, y

    coords = [xy(p) for p in points]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    circles = []
    for point, (x, y) in zip(points, coords):
        cls = "point monthly" if point[2].get("_analysis_source") == "monthly" else "point reading"
        circles.append(f'<circle class="{cls}" cx="{x:.1f}" cy="{y:.1f}" r="3.3"><title>{esc(fmt_time(point[0]))} · {esc(fmt_kwh(point[1]))} · {esc(source_label(point[2]))}</title></circle>')

    grid = []
    labels = []
    for i in range(5):
        y = pad_t + i * (height - pad_t - pad_b) / 4
        value = max_v - i * (max_v - min_v) / 4
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width-pad_r}" y2="{y:.1f}" class="gridline"/>')
        labels.append(f'<text x="{pad_l-8}" y="{y+4:.1f}" text-anchor="end">{value:.0f}</text>')
    labels.append(f'<text x="{pad_l}" y="{height-12}" text-anchor="start">{esc(fmt_time(points[0][0]))}</text>')
    labels.append(f'<text x="{width-pad_r}" y="{height-12}" text-anchor="end">{esc(fmt_time(points[-1][0]))}</text>')
    return f'''<div class="chart-wrap"><svg viewBox="0 0 {width} {height}" role="img" aria-label="Consumption chart">
{"".join(grid)}{"".join(labels)}<polyline class="chart-line" points="{poly}"/>{"".join(circles)}</svg></div>'''



def tariff_page(meter, error=""):
    mid = row_get(meter, "id")
    title = tr("Stromtarif", "Electricity tariff")
    body = topbar(title, meter_name(meter))
    with tariffs.connect(DB_FILE) as db:
        contracts = list(db.execute("SELECT id,name FROM web_contracts ORDER BY name,id"))
        history = list(db.execute("""SELECT a.since,c.name FROM web_assignments a JOIN web_contracts c
            ON c.id=a.contract WHERE meter=? ORDER BY a.since DESC""",(mid,)))
        prices = list(db.execute("""SELECT c.name,p.since,p.energy,p.monthly FROM web_prices p JOIN web_contracts c
            ON c.id=p.contract ORDER BY c.name,p.since DESC"""))
    if error:
        body += f'<p role="alert" class="detail-card">{esc(error)}</p>'
    def field(label, control):
        return f'<label>{esc(label)}{control}</label>'
    since = field(tr("Gültig ab","Effective from"), '<input required type="date" name="since">')
    rate = field(tr("Arbeitspreis (€/kWh)", "Energy price (€/kWh)"), '<input required name="energy" inputmode="decimal" placeholder="0,3084">')
    base = field(tr("Grundpreis (€/Monat)", "Base charge (€/month)"), '<input required name="monthly" inputmode="decimal" placeholder="0,00">')
    options = "".join(f'<option value="{cid}">{esc(name)}</option>' for cid,name in contracts)
    select = field(tr("Vertrag","Contract"), f'<select required name="contract">{options}</select>')
    def form(action, heading, fields):
        return f'''<details class="detail-card"><summary>{esc(heading)}</summary>
<form class="name-form tariff-form" method="post" action="/tariff">
<input type="hidden" name="token" value="{_ACTION_TOKEN}"><input type="hidden" name="id" value="{mid}">
<input type="hidden" name="action" value="{action}">{fields}
<button class="read-button">{esc(tr("Speichern","Save"))}</button></form></details>'''
    if history:
        body += '<section class="detail-card"><h2>'+esc(tr("Verträge dieses Zählers","Contracts for this meter"))+'</h2>'
        for day,name in history:
            body += f'<p>{esc(day)} · {esc(name)}</p>'
        body += '</section>'
    else:
        body += '<p>'+esc(tr("Für diesen Zähler ist noch kein Vertrag hinterlegt.","This meter has no assigned contract yet."))+'</p>'
    body += form("create",tr("Vertrag für diesen Zähler anlegen","Create a contract for this meter"),
                 field(tr("Vertragsname","Contract name"),'<input required maxlength="100" name="name">')+since+rate+base)
    if contracts:
        body += form("assign",tr("Vorhandenen Vertrag zuordnen","Assign existing contract"),select+since)
        body += form("price",tr("Preisänderung für einen Vertrag","New prices for a contract"),select+since+rate+base)
    if prices:
        body += '<section class="detail-card"><h2>'+esc(tr("Tarifhistorie","Price history"))+'</h2>'
        for name,day,energy,monthly in prices:
            body += f'<p><b>{esc(name)}</b> · {esc(day)}<br>{esc(energy)} €/kWh · {esc(monthly)} {esc(tr("€/Monat","€/month"))}</p>'
        body += '</section>'
    return page(title,body,"consumption",mid)


def tariff_context(mid):
    with tariffs.connect(DB_FILE) as db:
        rates = tariffs.schedule(db, mid)
        shared = db.execute("""SELECT 1 FROM web_assignments WHERE meter<>? AND contract IN
            (SELECT contract FROM web_assignments WHERE meter=?) LIMIT 1""",(mid,mid)).fetchone()
    return rates, bool(shared)


def cost_panel(mid, points):
    rates, shared = tariff_context(mid)
    body = '<section class="detail-card"><h2>'+esc(tr("Stromkosten","Electricity costs"))+'</h2>'
    if rates and len(points) >= 2:
        energy,base = tariffs.costs(points,rates)
        labels = [(tr("Verbrauchskosten des Zählers","Meter energy cost"),energy),
                  (tr("Grundpreis des Vertrags im Messzeitraum","Contract base charge for measured period"),base)]
        for label,value in labels:
            body += f'<p>{esc(label)} · <b>{tariffs.money(value,language()=="de")}</b></p>'
        if energy is not None and base is not None:
            if not shared:
                body += f'<p>{esc(tr("Verbrauch inkl. Vertragsgrundpreis","Energy plus contract base charge"))} · <b>{tariffs.money(energy+base,language()=="de")}</b></p>'
        else:
            body += '<p>'+esc(tr("Für die Berechnung werden durchgehende Tarifdaten und passende Zählerstände an Arbeitspreiswechseln benötigt.","Calculation requires tariff coverage and meter values at energy price changes."))+'</p>'
        body += '<small>'+esc(tr("Bei mehreren Zählern am selben Vertrag den Grundpreis nur einmal ansetzen.","Count the base charge once across meters sharing a contract."))+'</small>'
    elif not rates:
        body += '<p>'+esc(tr("Hinterlege einen Vertrag mit den Preisen für den Messzeitraum.","Add a contract with prices covering the measured period."))+'</p>'
    body += f'<a class="back-link" href="/tariff?id={mid}">{esc(tr("Stromtarif verwalten","Manage electricity tariff"))}</a></section>'
    return body


def consumption_page(meter, query):
    if meter is None:
        return page(tr("Verbrauch", "Consumption"), topbar(tr("Verbrauch", "Consumption")) + f'<div class="empty-card">{esc(tr("Kein Zähler vorhanden.", "No meter available."))}</div>', "consumption")
    mid = row_get(meter, "id")
    registers = available_registers(mid)
    valid_codes = {r[0] for r in registers}
    code = query.get("code", ["1.8.0"])[0]
    if code not in valid_codes:
        code = registers[0][0]
    period = query.get("period", ["months"])[0]
    if "from" in query or "to" in query:
        period = query.get("from",[""])[0] + "/" + query.get("to",[""])[0]
        if not calendar_bounds(period):
            return page(tr("Verbrauch","Consumption"), topbar(tr("Ungültiger Zeitraum","Invalid date range")) +
                        f'<a class="back-link" href="/consumption?id={mid}">{esc(tr("Zeitraum neu wählen","Choose period again"))}</a>', "consumption", mid)
    bounds = calendar_bounds(period)
    if not bounds and period not in ("months", "all", "30d", "90d", "365d"):
        period = "all"
    result = consumption_result(mid, code, period)
    points = result.get("points", [])
    delta = result.get("delta")

    body = topbar(tr("Verbrauch", "Consumption"), meter_name(meter))
    body += '<details class="filter-drawer"><summary>'+tr("Ansicht anpassen","View options")+'</summary>'
    body += meter_switcher(meter, "/consumption", {"code": code, "period": period})

    code_links = []
    for c, de, en, count in registers:
        params = urlencode({"id": mid, "code": c, "period": period})
        cls = "chip active" if c == code else "chip"
        code_links.append(f'<a class="{cls}" href="/consumption?{params}">{esc(c)} <span>{esc(de if language()=="de" else en)}</span></a>')
    body += '<div class="chip-row">' + "".join(code_links) + '</div>'

    periods = [("months", tr("Monate","Months")), ("all", tr("Gesamt", "All")), ("30d", "30T" if language()=="de" else "30d"), ("90d", "90T" if language()=="de" else "90d"), ("365d", "1J" if language()=="de" else "1y")]
    body += '<div class="segmented">' + "".join(
        f'<a class="{"active" if key==period else ""}" href="/consumption?{urlencode({"id":mid,"code":code,"period":key})}">{esc(label)}</a>'
        for key, label in periods
    ) + '</div>'

    body += billing_filters(mid,code,period) + "</details>"

    if period == "months":
        rates, shared = tariff_context(mid) if code == "1.8.0" else ({}, False)
        body += monthly_tiles(mid, code, points, rates, shared)
        if code == "1.8.0":
            body += f'<a class="back-link" href="/tariff?id={mid}">{tr("Stromtarif verwalten","Manage tariff")}</a>'
        return page(tr("Verbrauch","Consumption"), '<main class="usage">'+body+'</main>', "consumption",mid)
    if bounds:
        body += f'<a class="months-back" href="/consumption?{urlencode({"id":mid,"code":code})}">← {tr("Alle Monate","All months")}</a>'
        end_day = (bounds[1] - timedelta(days=1)).strftime("%d.%m.%Y")
        body += topbar(bounds[0].strftime("%d.%m.%Y") + " – " + end_day)
        if len(points) >= 2:
            complete = points[0][0] == bounds[0] and points[-1][0] == bounds[1]
            coverage = tr("Vollständig gemessen","Fully measured") if complete else tr("Teilzeitraum · nur zwischen vorhandenen Zählerständen","Partial period · between available meter readings")
            body += f'<p>{esc(coverage)} · {fmt_time(points[0][0])} → {fmt_time(points[-1][0])}</p>'


    if len(points) >= 2:
        first, last = points[0], points[-1]
        seconds = (last[0] - first[0]).total_seconds()
        per_day = (delta / Decimal(str(seconds / 86400))) if delta is not None and seconds > 0 else None
        body += chart_svg(points)
        body += f'''<section class="stat-grid consumption-stats">
<article class="stat-card emphasis"><div class="stat-label">{esc(tr("Verbrauch", "Consumption"))}</div><div class="stat-value">{esc(fmt_kwh(delta))}</div><div class="stat-note">{esc(code)}</div></article>
<article class="stat-card"><div class="stat-label">{esc(tr("Ø pro Tag", "Avg. per day"))}</div><div class="stat-value">{esc(fmt_kwh(per_day))}</div><div class="stat-note">{esc(tr("ohne Schätzwerte", "no estimates"))}</div></article>
<article class="stat-card"><div class="stat-label">{esc(tr("Zeitraum", "Period"))}</div><div class="stat-value small">{esc(fmt_time(first[0]))}</div><div class="stat-note">→ {esc(fmt_time(last[0]))}</div></article>
</section>'''

        reading_count = sum(1 for p in points if p[2].get("_analysis_source") == "reading")
        monthly_count = sum(1 for p in points if p[2].get("_analysis_source") == "monthly")
        body += f'''<div class="legend"><span><i class="legend-dot reading"></i>{reading_count} {esc(tr("Auslesungen", "readings"))}</span><span><i class="legend-dot monthly"></i>{monthly_count} {esc(tr("Monatsvorwerte", "monthly values"))}</span></div>'''
        body += f'''<section class="source-grid"><article><span>{esc(tr("Start", "Start"))}</span><b>{esc(fmt_kwh(first[1]))}</b><small>{esc(fmt_time(first[0]))} · {esc(source_label(first[2]))}</small></article><article><span>{esc(tr("Ende", "End"))}</span><b>{esc(fmt_kwh(last[1]))}</b><small>{esc(fmt_time(last[0]))} · {esc(source_label(last[2]))}</small></article></section>'''
    else:
        body += f'<div class="empty-card">{esc(tr("Für diesen Zeitraum sind nicht genügend Werte vorhanden.", "Not enough values are available for this period."))}</div>'

    if code == "1.8.0":
        body += cost_panel(mid, points)
    return page(tr("Verbrauch", "Consumption"), '<main class="usage">'+body+'</main>', "consumption", mid)


def readings_page(meter):
    if meter is None:
        return page(tr("Auslesungen", "Readings"), topbar(tr("Auslesungen", "Readings")), "readings")
    mid = row_get(meter, "id")
    readings = recent_readings(mid, 100)
    body = topbar(tr("Auslesungen", "Readings"), meter_name(meter))
    body += meter_switcher(meter, "/readings")
    rows = []
    for r in readings:
        import_value = core.stored_energy_kwh(r, "1.8.0")
        export_value = core.stored_energy_kwh(r, "2.8.0")
        rid = row_get(r, "id")
        rows.append(f'''<a class="reading-row" href="/reading?id={rid}"><div><b>{esc(fmt_time(row_get(r,'read_at'), seconds=True))}</b><span>{esc(row_get(r,'protocol') or meter_protocol(meter,r))} · {esc(valid_text(r))}</span></div><div class="reading-values"><b>{esc(fmt_kwh(import_value))}</b><span>{esc(fmt_kwh(export_value))}</span></div></a>''')
    body += '<section class="reading-list">' + ("".join(rows) if rows else f'<div class="empty-card">{esc(tr("Keine Auslesungen gespeichert.", "No readings stored."))}</div>') + '</section>'
    return page(tr("Auslesungen", "Readings"), body, "readings", mid)


def meter_detail_page(meter):
    if meter is None:
        return page(tr("Technische Details", "Technical details"), topbar(tr("Technische Details", "Technical details")))
    mid = row_get(meter, "id")
    latest = latest_reading(mid)
    body = topbar(tr("Technische Details", "Technical details"), meter_name(meter))
    body += f'''<section class="detail-card"><dl>
<dt>{esc(tr("Zählernummer", "Meter number"))}</dt><dd>{esc(meter_number(meter))}</dd>
<dt>{esc(tr("Protokoll", "Protocol"))}</dt><dd>{esc(meter_protocol(meter, latest))}</dd>
<dt>{esc(tr("Letzte Auslesung", "Latest reading"))}</dt><dd>{esc(fmt_time(row_get(latest,'read_at'), True))}</dd>
<dt>{esc(tr("Prüfung", "Validation"))}</dt><dd>{esc(valid_text(latest))}</dd>
</dl></section>'''
    if latest is not None:
        rid = row_get(latest, "id")
        body += f'<a class="primary-link" href="/reading?id={rid}">{esc(tr("Alle Werte der letzten Auslesung", "All values from latest reading"))}</a>'
    return page(tr("Technische Details", "Technical details"), body, "dashboard", mid)


def reading_detail_page(reading_id):
    try:
        reading = core.get_reading(int(reading_id))
    except Exception:
        reading = None
    if reading is None:
        return page(tr("Auslesung", "Reading"), topbar(tr("Auslesung nicht gefunden", "Reading not found")))
    try:
        meter = core.get_meter_by_id(row_get(reading, "meter_id"))
    except Exception:
        meter = None
    vals = core.decode_values(reading)
    entries = []
    for key in sorted(vals.keys(), key=str):
        obj = vals[key] if isinstance(vals[key], dict) else {"raw": vals[key]}
        raw = obj.get("raw")
        value = obj.get("value")
        unit = obj.get("unit")
        shown = value if value is not None else raw
        if shown is None:
            shown = "—"
        if unit and value is not None:
            shown = f"{shown} {unit}"
        entries.append(f'<tr><th>{esc(key)}</th><td>{esc(shown)}</td></tr>')
    body = topbar(tr("Auslesung", "Reading"), fmt_time(row_get(reading, "read_at"), True), valid_text(reading))
    body += f'<a class="back-link" href="/readings?id={row_get(reading,"meter_id")}">← {esc(tr("Auslesungen", "Readings"))}</a>'
    body += f'<section class="detail-card"><div class="meta-row"><span>{esc(meter_name(meter) if meter else "—")}</span><span>{esc(row_get(reading,"protocol") or "—")}</span></div><div class="table-wrap"><table><tbody>{"".join(entries)}</tbody></table></div></section>'
    return page(tr("Auslesung", "Reading"), body, "readings", row_get(reading, "meter_id"))


class IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    server_version = "TermuMeterWeb/2"

    def parse_request(self):
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host", [])
        port = self.server.server_port
        if len(hosts) != 1 or hosts[0].lower() not in {
            f"localhost:{port}", f"[::1]:{port}", f"127.0.0.1:{port}"
        }:
            self.send_error(403)
            return False
        return True

    def send_bytes(self, status, data, content_type, cache_control="no-store"):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Mobile browsers may cancel an in-flight navigation when the user
            # taps another view. This is normal and must not become a 500/trace.
            return False

    def send_html(self, html_text, status=200):
        self.send_bytes(status, html_text.encode("utf-8"), "text/html; charset=utf-8")

    def send_json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(status, data, "application/json; charset=utf-8")

    def serve_asset(self, name):
        if name not in ("style.css", "app.js"):
            self.send_html("Not found", 404)
            return
        path = ASSET_DIR / name
        try:
            data = path.read_bytes()
        except OSError:
            self.send_html("Asset not found", 404)
            return
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_bytes(200, data, ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype == "application/javascript" else ""), "private, max-age=3600")

    def meter_name_form(self, raw_id, error="", status=200, entered=None):
        if not re.fullmatch(r"[1-9][0-9]{0,17}", raw_id):
            self.send_error(404)
            return
        mid = int(raw_id)
        meter = core.get_meter_by_id(mid)
        if meter is None:
            self.send_error(404)
            return
        title = tr("Zähler benennen", "Name meter")
        body = topbar(title, meter_number(meter))
        value = row_get(meter, "name", "") if entered is None else entered
        body += f'''<form class="detail-card name-form" method="post" action="/meter/name">
<input type="hidden" name="token" value="{esc(_ACTION_TOKEN)}">
<input type="hidden" name="id" value="{mid}">
<label for="meter-name">{esc(tr("Zählername", "Meter name"))}</label>
<input id="meter-name" name="name" required value="{esc(value)}">
<div role="alert">{esc(error)}</div>
<button class="read-button">{esc(tr("Speichern", "Save"))}</button>
<a class="back-link" href="/meter/overview?id={mid}">{esc(tr("Abbrechen", "Cancel"))}</a></form>'''
        self.send_html(page(title, body, "meters", mid), status)

    def save_meter_name(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                self.send_error(400)
                return
            form = parse_qs(self.rfile.read(size).decode(), keep_blank_values=True,
                            max_num_fields=3, errors="strict")
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        if form.get("token") != [_ACTION_TOKEN]:
            self.send_error(403)
            return
        raw_id = form.get("id", [""])[0]
        if not re.fullmatch(r"[1-9][0-9]{0,17}", raw_id):
            self.send_error(404)
            return
        name = form.get("name", [""])[0].strip()
        try:
            if not name or len(name) > 100 or any(ord(ch) < 32 for ch in name):
                self.meter_name_form(raw_id, tr("Bitte 1 bis 100 Zeichen in einer Zeile eingeben.",
                                                "Enter 1 to 100 characters on one line."), 400, name)
                return
            mid = int(raw_id)
            if core.get_meter_by_id(mid) is None:
                self.send_error(404)
                return
            core.set_meter_name(mid, name)
        except sqlite3.Error:
            self.meter_name_form(raw_id, tr("Speichern fehlgeschlagen. Bitte erneut versuchen.",
                                            "Could not save. Please try again."), 503, name)
            return
        self.send_response(303)
        self.send_header("Location", f"/meter/overview?id={mid}")
        self.end_headers()

    def tariff_request(self, fields, saving=False):
        raw = fields.get("id", [""])[0]
        if not re.fullmatch(r"[1-9][0-9]{0,17}", raw):
            self.send_error(404)
            return
        meter = core.get_meter_by_id(int(raw))
        if meter is None:
            self.send_error(404)
            return
        if not saving:
            self.send_html(tariff_page(meter))
            return
        try:
            with tariffs.connect(DB_FILE) as db:
                tariffs.save(db,int(raw),{key: values[0] for key,values in fields.items()})
        except (KeyError,ValueError,OverflowError,sqlite3.IntegrityError):
            self.send_html(tariff_page(meter,tr("Bitte Eingaben prüfen. Je Vertragspreis oder Zählerzuordnung ist nur ein Eintrag pro Startdatum möglich.","Check your entries. Each contract price or meter assignment needs a distinct start date.")),400)
            return
        except sqlite3.OperationalError:
            self.send_error(503)
            return
        self.send_response(303)
        self.send_header("Location",f"/consumption?id={raw}&code=1.8.0")
        self.end_headers()

    def post_tariff(self):
        try:
            size = int(self.headers.get("Content-Length","0"))
            if not 0 < size <= 4096:
                raise ValueError
            fields = parse_qs(self.rfile.read(size).decode(),max_num_fields=9,errors="strict")
        except ValueError:
            self.send_error(400)
            return
        if fields.get("token") != [_ACTION_TOKEN]:
            self.send_error(403)
            return
        self.tariff_request(fields,True)

    def do_GET(self):
        started = time.perf_counter()
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/tariff":
            self.tariff_request(q)
            return
        if u.path == "/api/read/status":
            self.send_json(_read_state_copy())
            return
        if u.path.startswith("/static/"):
            self.serve_asset(u.path.rsplit("/", 1)[-1])
            return
        if u.path == "/meter/name":
            self.meter_name_form(q.get("id", [""])[0])
            return
        meter = select_meter(q.get("id", [None])[0])
        try:
            if u.path == "/":
                content = meters_page(meter, overview=True)
            elif u.path == "/meter/overview":
                content = dashboard(meter)
            elif u.path == "/meters":
                content = meters_page(meter)
            elif u.path == "/consumption":
                content = consumption_page(meter, q)
            elif u.path == "/readings":
                content = readings_page(meter)
            elif u.path == "/meter":
                content = meter_detail_page(meter)
            elif u.path == "/reading":
                rid = q.get("id", [""])[0]
                content = reading_detail_page(rid)
            else:
                content = page("404", topbar("404") + f'<div class="empty-card">{esc(tr("Seite nicht gefunden.", "Page not found."))}</div>')
                self.send_html(content, 404)
                return
            self.send_html(content)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            error = page(tr("Fehler", "Error"), topbar(tr("Webansicht-Fehler", "Web UI error")) + f'<div class="empty-card">{esc(type(exc).__name__)}: {esc(exc)}</div>')
            self.send_html(error, 500)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if not u.path.startswith("/static/"):
                print(f"[web] {u.path} · {elapsed_ms:.0f} ms")

    def do_POST(self):
        u = urlparse(self.path)
        if u.path in ("/heimenergie/send", "/heimenergie/settings"):
            ha_sync.handle(self, sys.modules[__name__], u.path)
            return
        if u.path == "/meter/name":
            self.save_meter_name()
            return
        if u.path == "/tariff":
            self.post_tariff()
            return
        if u.path != "/api/read/start":
            self.send_json({"error": "not found"}, 404)
            return
        if self.headers.get("X-TermuMeter-Action") != _ACTION_TOKEN:
            self.send_json({"error": "forbidden"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length > 4096:
            self.send_json({"error": "request too large"}, 413)
            return
        if length:
            self.rfile.read(length)
        started, state = start_read_job()
        self.send_json(state, 202 if started else 409)

    def log_message(self, fmt, *args):
        print(f"[web] {self.client_address[0]} - {fmt % args}")


def _handle_sigterm(_signum, _frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, _handle_sigterm)
    core.init_database()
    print(f"TermuMeter {core.APP_VERSION} · {WEB_VERSION}")
    print(tr("Webansicht: nur lokal · Browser-Auslesung aktiviert", "Web UI: localhost only · browser reading enabled"))
    print("http://localhost:8080")
    print("http://[::1]:8080")
    print(tr("Beenden mit Ctrl+C", "Stop with Ctrl+C"))
    server = IPv6ThreadingHTTPServer((HOST, PORT), Handler)
    ha_sync.start(sys.modules[__name__])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n" + tr("Webansicht beendet.", "Web UI stopped."))
    finally:
        stop_active_read()
        server.server_close()


if __name__ == "__main__":
    main()
