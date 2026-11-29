"""Event aktivieren, von Hand oder automatisch beim Start der Box.

Beim Start des Dienstes fragt der Uploader den Shop nach den Events seiner Box
(eigener Schlüssel, Migration 019 im Shop) und aktiviert nach den Regeln in
eventwahl.py das passende. Das muss geschehen, bevor pibooth startet: pibooth
liest Vorlage und Fotoanzahl nur beim Start. Das Startskript
(box/start_pibooth_reliable.sh) wartet deshalb auf /api/bereit.

Mit dem gemeinsamen Schlüssel (Antwort ohne «fotobox») wählt der Uploader
nichts selbst: dann bleibt alles wie bisher, Event von Hand wählen.
"""

import json
import os
import subprocess
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

from eventwahl import waehle_event
from uploadplan import heimnetz_verbunden
from uploader import (
    REQUEST_TIMEOUT,
    _api_headers,
    _api_url,
    api_download_template,
    api_get_event_status,
    get_new_photos,
    init_db,
    load_config,
    update_pibooth_captures,
)

WARTEN_AUF_NETZ = 25  # Sekunden; danach startet pibooth mit dem bisherigen Event

# Zustand der automatischen Wahl, für /api/bereit und die Startseite
zustand = {"bereit": False, "meldung": "Eventwahl läuft …", "zeit": None, "fotobox": None}
_sperre = threading.Lock()


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def aktive_verbindungen():
    """Namen der aktiven NetworkManager-Verbindungen."""
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "NAME", "connection", "show", "--active"],
                             capture_output=True, text=True, timeout=10).stdout
        return [z.replace("\\:", ":") for z in out.splitlines() if z.strip()]
    except (OSError, subprocess.SubprocessError):
        return []


def box_zu_hause(config_path):
    """Ist die Box mit einem Heimnetz verbunden? Ohne eingetragenes Heimnetz
    False: Dann gilt sie als «beim Kunden» und behält ihr Event bis zum
    Mietende (die vorsichtigere Wahl)."""
    from uploader import load_raw_config
    heimnetze = load_raw_config(config_path).get("heimnetze", [])
    return bool(heimnetze) and heimnetz_verbunden(aktive_verbindungen(), heimnetze)


def pibooth_neu_starten():
    """Beendet pibooth und startet es über das Startskript neu, damit es die
    neue Vorlage und Fotoanzahl liest. Gestartet wird über den Dienstmanager des
    Benutzers (systemd-run --user), sonst beendete ein Neustart des Uploaders
    pibooth mit. Gibt eine kurze Beschreibung zurück."""
    subprocess.run(["pkill", "-f", "pibooth_env/bin/[p]ibooth"], capture_output=True)
    time.sleep(3)
    skript = str(Path.home() / "start_pibooth_reliable.sh")
    umgebung = dict(os.environ, DISPLAY=":0", XAUTHORITY=str(Path.home() / ".Xauthority"),
                    XDG_RUNTIME_DIR="/run/user/%d" % os.getuid(),
                    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/%d/bus" % os.getuid())
    try:
        r = subprocess.run(["systemd-run", "--user", "--collect", "--unit=pibooth-neustart-%d" % int(time.time()),
                            "--setenv=DISPLAY=:0", "--setenv=XAUTHORITY=" + umgebung["XAUTHORITY"], skript],
                           env=umgebung, capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            return "pibooth neu gestartet"
        print(f"[AUTO] systemd-run --user scheiterte: {r.stderr.strip()[:200]}")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[AUTO] systemd-run --user nicht möglich: {e}")
    subprocess.Popen(["setsid", skript], env=umgebung, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return "pibooth neu gestartet (Rückfall setsid)"


def pibooth_laeuft():
    try:
        return subprocess.run(["pgrep", "-f", "pibooth_env/bin/[p]ibooth"],
                              capture_output=True).returncode == 0
    except OSError:
        return False


def _setze(bereit=None, meldung=None, fotobox=None):
    with _sperre:
        if bereit is not None:
            zustand["bereit"] = bereit
        if meldung is not None:
            zustand["meldung"] = meldung
            print(f"[AUTO] {meldung}")
        if fotobox is not None:
            zustand["fotobox"] = fotobox
        zustand["zeit"] = datetime.now().strftime("%d.%m.%Y %H:%M")


def lade_aktiv(state_path):
    p = Path(state_path)
    if p.exists():
        try:
            data = json.loads(p.read_text())
            if data.get("id"):
                return data
        except (json.JSONDecodeError, KeyError):
            pass
    return None


def speichere_aktiv(state_path, event):
    tmp = Path(str(state_path) + ".neu")
    tmp.write_text(json.dumps(event, ensure_ascii=False, indent=2))
    tmp.replace(state_path)


def _vorlage_und_fotoanzahl(config, event):
    """Holt die Vorlage und setzt captures in pibooth.cfg. Gibt (template_url, ok, captures)."""
    template_url = event.get("template_url")
    template_path = config.get("template_path", "")
    template_ok = None
    if template_url and template_path:
        template_ok = api_download_template(config, template_url, template_path)["success"]
    captures = event.get("captures", [1])
    if config.get("pibooth_cfg_path"):
        res = update_pibooth_captures(config["pibooth_cfg_path"], captures)
        if not res["success"]:
            print(f"[AUTO] pibooth.cfg-Update fehlgeschlagen: {res.get('error')}")
    return template_url or "", template_ok, captures


def aktiviere_event(config, event_id, state_path, quelle):
    """Aktiviert ein Event neu: Status holen, Vorlage und Fotoanzahl setzen,
    Aktivierungszeit und Boot-ID merken. Gibt (ok, event_oder_fehler)."""
    result = api_get_event_status(config, event_id)
    if not result["success"]:
        return False, result["error"]
    event = result["event"]
    event["_activated_at"] = datetime.now(timezone.utc).isoformat()
    event["_activated_boot_id"] = boot_id()
    event["_environment"] = config.get("active_environment", "production")
    event["_quelle"] = quelle
    url, ok, captures = _vorlage_und_fotoanzahl(config, event)
    event["_template_url"] = url
    event["_template_ok"] = ok
    event["_captures"] = captures
    speichere_aktiv(state_path, event)
    return True, event


def _auffrischen(config, bisher, state_path):
    """Bisheriges Event behalten: Angaben, Vorlage und Fotoanzahl aus dem Shop
    auffrischen, Aktivierungszeit und Boot-ID aber nicht anfassen (der
    Zeitfilter beim Hochladen hängt daran)."""
    result = api_get_event_status(config, bisher["id"])
    if not result["success"]:
        return False
    event = result["event"]
    for feld in ("_activated_at", "_activated_boot_id", "_environment", "_quelle"):
        if feld in bisher:
            event[feld] = bisher[feld]
    url, ok, captures = _vorlage_und_fotoanzahl(config, event)
    event["_template_url"] = url
    event["_template_ok"] = ok
    event["_captures"] = captures
    speichere_aktiv(state_path, event)
    return True


def _offene_fotos(config, bisher, db_path):
    try:
        ts = datetime.fromisoformat(bisher.get("_activated_at", "")).timestamp()
    except (TypeError, ValueError):
        ts = None
    db = init_db(db_path)
    try:
        return len(get_new_photos(db, config, bisher["id"], ts, config.get("activation_buffer_minutes", 5)))
    finally:
        db.close()


def _events_der_box(config):
    """Fragt /api/events/active. Gibt (fotobox_name oder None, events) oder wirft."""
    resp = requests.get(_api_url(config, "/api/events/active"), headers=_api_headers(config), timeout=REQUEST_TIMEOUT)
    data = resp.json()
    if resp.status_code != 200 or not data.get("success"):
        raise RuntimeError(data.get("error", f"HTTP {resp.status_code}"))
    return data.get("fotobox"), data.get("events", [])


def eventwahl_beim_start(config_path, state_path, db_path, offene_zaehler=None):
    """Läuft einmal beim Start des Dienstes (eigener Faden)."""
    try:
        config = load_config(config_path)
        if not config.get("api_key"):
            _setze(True, "Kein API-Schlüssel eingetragen: Event von Hand wählen.")
            return

        frist = time.monotonic() + WARTEN_AUF_NETZ
        while True:
            try:
                fotobox, events = _events_der_box(config)
                break
            except (requests.RequestException, ValueError) as e:
                if time.monotonic() > frist:
                    bisher = lade_aktiv(state_path)
                    name = bisher.get("event_name") if bisher else "keins"
                    _setze(True, f"Shop nicht erreichbar ({type(e).__name__}): bisheriges Event bleibt ({name}).")
                    return
                time.sleep(3)

        if not fotobox:
            _setze(True, "Gemeinsamer Schlüssel: Event wie bisher von Hand wählen.")
            return
        _setze(fotobox=fotobox)

        if pibooth_laeuft():
            _setze(True, "pibooth läuft schon: Eventwahl erst beim nächsten Start.")
            return

        bisher = lade_aktiv(state_path)
        umgebung = config.get("active_environment", "production")
        offene = 0
        if bisher and bisher.get("_environment") == umgebung and any(int(e["id"]) == int(bisher["id"]) for e in events):
            # wie der Upload selbst: nach Sitzung (hochladen.offene_fotos), sonst alter Zeitfilter
            offene = (offene_zaehler(int(bisher["id"]), {int(e["id"]) for e in events})
                      if offene_zaehler else _offene_fotos(config, bisher, db_path))

        zu_hause = box_zu_hause(config_path)
        event, behalten, grund = waehle_event(bisher, events, date.today(), offene, umgebung, zu_hause)

        if event is None:
            if bisher is not None:
                Path(state_path).unlink(missing_ok=True)
                _setze(True, f"{fotobox}: {grund}; bisheriges Event «{bisher.get('event_name')}» abgewählt.")
            else:
                _setze(True, f"{fotobox}: {grund}.")
            return

        if behalten:
            _auffrischen(config, bisher, state_path)
            _setze(True, f"{fotobox}: «{event.get('event_name')}» ({event.get('event_date')}) {grund}.")
            return

        ok, res = aktiviere_event(config, int(event["id"]), state_path, "automatisch")
        if ok:
            _setze(True, f"{fotobox}: «{res.get('event_name')}» ({res.get('event_date')}) automatisch aktiviert, {grund}.")
        else:
            _setze(True, f"{fotobox}: Aktivieren von Event {event['id']} fehlgeschlagen: {res}")
    except Exception as e:  # pibooth darf nie auf uns warten müssen
        _setze(True, f"Eventwahl abgebrochen: {e}")
