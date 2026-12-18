"""Transfer validated TermuMeter readings to one paired Home Assistant instance."""
import json
import os
import secrets
import sys
import threading
import tempfile
import html
from urllib.parse import parse_qs
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "data" / "heimenergie-pairing.json"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def setup(web):
    if CONFIG.exists():
        config = json.loads(CONFIG.read_text())
        print("Bereits gekoppelt. Zähler-ID:", config["meter"])
    else:
        meters = {int(m["id"]): m for m in web.all_meters()}
        if not meters:
            raise ValueError("Zuerst den Haushaltszähler mit TermuMeter auslesen.")
        for mid, meter in meters.items():
            print(f"{mid}: {web.meter_name(meter)} · {web.meter_number(meter)}")
        mid = int(input("ID deines Haushaltszählers: "))
        if mid not in meters:
            raise ValueError("Unbekannte Zähler-ID")
        url = input("Lokale Home-Assistant-Adresse inkl. http(s):// und ggf. Port: ").strip().rstrip("/")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.path or parts.query or parts.fragment:
            raise ValueError("Bitte die Basisadresse deiner HA-Instanz eingeben.")
        config = {"meter": mid, "url": url, "key": "tm_" + secrets.token_urlsafe(32)}
        with os.fdopen(os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(config, f)
    print("Schlüssel für die TermuMeter-Integration in Home Assistant:")
    print(config["key"])


def readings(web, mid):
    history = []
    monthly = {}
    for record in web.core.get_history(meter_id=mid, limit=1000000):
        if not record["bcc_valid"]:
            continue
        rid = int(record["id"])
        read_at = datetime.fromisoformat(record["read_at"]).astimezone()
        value = web.core.stored_energy_kwh(record, "1.8.0")
        if value is not None:
            history.append([read_at.isoformat(), str(value), rid])
        values = web.core.decode_values(record)
        for point in web.core.historical_register_points(values, "1.8.0"):
            date = point["date"].astimezone()
            if date > read_at:
                continue
            stamp = date.isoformat()
            if stamp not in monthly or monthly[stamp][2] < rid:
                monthly[stamp] = [stamp, str(point["value"]), rid]
    if not history:
        raise ValueError("Keine geprüfte Auslesung mit 1.8.0 für diesen Zähler.")
    history.sort(key=lambda p: (datetime.fromisoformat(p[0]).timestamp(), p[2]))
    when, value, rid = history[-1]
    latest = {"meter_id": mid, "reading_id": rid, "kwh": value,
              "read_at": when, "previous_at": None, "delta": None}
    from decimal import Decimal
    for earlier, prev, _ in reversed(history[:-1]):
        if datetime.fromisoformat(earlier) < datetime.fromisoformat(when):
            delta = Decimal(value) - Decimal(prev)
            if delta >= 0:
                latest.update(previous_at=earlier, delta=str(delta))
            break
    return latest, history, list(monthly.values())


def send(config, row):
    request = Request(config["url"] + "/api/webhook/" + config["key"],
                      data=json.dumps(row).encode(), headers={"Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            ack = json.loads(response.read(2048))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read(2048)).get("error", "")
        except (AttributeError, ValueError):
            detail = ""
        raise ValueError(f"Home Assistant meldet HTTP {exc.code}: {str(detail)[:160]}") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Home Assistant nicht erreichbar. Adresse und Heim-WLAN prüfen.") from None
    except ValueError:
        raise ValueError("Keine Empfangsbestätigung. Kopplungsschlüssel und Integration prüfen.") from None
    if not isinstance(ack, dict) or (ack.get("accepted") != row["reading_id"] or ack.get("history_count") != len(row["history"]) or ack.get("monthly_count") != len(row["monthly"])):
        raise ValueError("Home Assistant hat die Auslesung nicht bestätigt.")


PREFS = ROOT / "data" / "heimenergie-sync.json"
schedule = threading.Condition()
transfer = threading.Lock()
interval = 0
last_signature = None
status = "Bereit"


def seconds(value):
    value = int(value)
    if value != 0 and not 30 <= value <= 30 * 86400:
        raise ValueError("Intervall zwischen 30 Sekunden und 30 Tagen wählen.")
    return value


def synchronize(web, manual=True):
    global status, last_signature
    with transfer:
        try:
            signature = web.data_signature()
            if not manual and signature == last_signature:
                return status
            cfg = json.loads(CONFIG.read_text())
            row, history, monthly = readings(web, cfg["meter"])
            for i in range(0, max(len(history), len(monthly)), 64):
                send(cfg, dict(row, history=history[i:i + 64], monthly=monthly[i:i + 64]))
            last_signature = signature
            status = f"Bestätigt · {row['kwh']} kWh · {len(history)} Auslesungen · {len(monthly)} Monatsvorwerte · " + datetime.now().strftime("%d.%m. %H:%M")
        except (ValueError, OSError, KeyError) as exc:
            status = str(exc)
            raise
        return status


def configure(value):
    global interval
    with schedule:
        with tempfile.NamedTemporaryFile(mode="w", dir=PREFS.parent, delete=False) as fh:
            json.dump({"seconds": value}, fh)
        os.replace(fh.name, PREFS)
        interval = value
        schedule.notify_all()


def start(web):
    global interval
    if not CONFIG.exists():
        return
    try:
        interval = seconds(json.loads(PREFS.read_text())["seconds"])
    except (ValueError, OSError, KeyError):
        interval = 0

    def run():
        while True:
            with schedule:
                if not interval:
                    schedule.wait_for(lambda: interval != 0)
                if schedule.wait(timeout=interval):
                    continue
            try:
                synchronize(web, manual=False)
            except Exception as exc:
                print("HeimEnergie:", type(exc).__name__, flush=True)
    threading.Thread(target=run, name="heimenergie-sync", daemon=True).start()


def panel(token):
    if not CONFIG.exists():
        return ""
    mode = "Manuell" if not interval else f"Automatisch · alle {interval} s"
    number, unit = interval or 1, 1
    for step in (86400, 3600, 60):
        if interval and interval % step == 0:
            number, unit = interval // step, step
            break
    units = "".join(f'<option value="{n}" {"selected" if n == unit else ""}>{label}</option>'
                    for n, label in [(1, "Sekunden"), (60, "Minuten"), (3600, "Stunden"), (86400, "Tage")])
    hidden = f'<input type="hidden" name="token" value="{html.escape(token)}">'
    return f'''<section id="heimenergie" class="hero-card"><h2>HeimEnergie</h2>
<form action="/heimenergie/send" method="post">{hidden}<button>Jetzt abgleichen</button></form>
<p>{html.escape(status)}</p><details><summary>{mode} · Einstellungen</summary>
<form method="post" action="/heimenergie/settings">{hidden}
<label><input type="checkbox" name="auto" value="1" {"checked" if interval else ""}> Automatisch abgleichen</label>
<p><label>Alle <input type="number" name="number" min="1" value="{number}" required></label>
<select name="unit" aria-label="Zeiteinheit">{units}</select></p>
<small>30 Sekunden bis 30 Tage</small> <button>Speichern</button></form></details></section>'''


def handle(handler, web, path):
    try:
        size = int(handler.headers.get("Content-Length", "0"))
        if not 0 < size <= 1024:
            raise ValueError("Ungültige Eingabe")
        form = parse_qs(handler.rfile.read(size).decode(), max_num_fields=5)
        if form.get("token") != [web._ACTION_TOKEN]:
            handler.send_error(403)
            return
        if path.endswith("/settings"):
            value = 0
            if form.get("auto"):
                unit = int(form["unit"][0])
                if unit not in (1, 60, 3600, 86400):
                    raise ValueError("Ungültige Einheit")
                value = seconds(int(form["number"][0]) * unit)
                if not value:
                    raise ValueError("Intervall zu kurz")
            configure(value)
        else:
            synchronize(web)
    except (ValueError, OSError, KeyError) as exc:
        handler.send_html(web.page("HeimEnergie", f'<p>{html.escape(str(exc))}</p><a href="/">Zur Übersicht</a>'), 400)
        return
    handler.send_response(303)
    handler.send_header("Location", "/#heimenergie")
    handler.end_headers()


if __name__ == "__main__":
    import web
    try:
        web.core.init_database()
        if sys.argv[1:] == ["setup"]:
            setup(web)
        elif sys.argv[1:] == ["send"]:
            print(synchronize(web))
        else:
            sys.exit("Aufruf: python ha_sync.py setup | send")
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(str(exc))
