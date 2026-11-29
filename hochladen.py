"""Automatisch hochladen (Schritt 3 und 4 aus PLAN-fotobox-ablauf.md).

Eine Hintergrundschleife prüft jede Minute (config.json «check_interval»):
1. neue Fotos im Fotoordner der laufenden Sitzung zuordnen,
2. ob die Box mit einem Heimnetz verbunden ist (dann ist die Sitzung eine
   Probe-Sitzung und ihre Fotos bleiben auf der Box),
3. alle 10 Minuten die Events der Box beim Shop (nur mit eigenem Schlüssel
   der Box lädt die Schleife überhaupt hoch),
4. Fotos hochladen, jedes zum Event seiner Sitzung (uploadplan.py).

Fehler werden gezählt und angezeigt; ein Foto, das fünfmal scheitert, ruht bis
zum nächsten Start des Uploaders. Nichts wird gelöscht.
"""

import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

from automatik import (aktive_verbindungen, aktiviere_event, boot_id, lade_aktiv, pibooth_laeuft,
                       pibooth_neu_starten)
from eventwahl import waehle_event
from uploader import (
    REQUEST_TIMEOUT,
    _api_headers,
    _api_url,
    is_uploaded,
    load_config,
    load_raw_config,
    mark_uploaded,
)
from uploadplan import (
    upload_ergebnis,
    erste_sitzung_beim_start,
    heimnetz_verbunden,
    ist_probe,
    neue_zuordnungen,
    plane_uploads,
)

EVENTS_ALLE_SEKUNDEN = 600
# Zeitlimit je Foto. Ein einziger Wert, weil requests das ganze Foto in einem Sendevorgang schickt
# und dafür das Verbindungs-Limit als Gesamtdauer gilt: 300 s reichen bei 0,4 Mbit/s für rund 15 MB
# (ein Foto hat 1,5–2,6 MB). Getrennte Werte (15, 300) liessen 2,6 MB bei 0,4 Mbit/s nach 15 s scheitern.
UPLOAD_ZEITLIMIT_SEKUNDEN = 300
ZUSTAND_ALLE_SEKUNDEN = 120     # Lebenszeichen für die Ampel im Admin
KAMERA_USB = ("04a9:", "04b0:", "054c:", "04cb:")   # Canon, Nikon, Sony, Fujifilm
HOECHSTENS_JE_DURCHLAUF = 60
FEHLER_BIS_PAUSE = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sitzungen (
    boot_id   TEXT PRIMARY KEY,
    nr        INTEGER NOT NULL,
    beginn    TEXT NOT NULL,
    probe     INTEGER NOT NULL DEFAULT 0,
    event_id  INTEGER,
    umgebung  TEXT
);
CREATE TABLE IF NOT EXISTS foto_sitzung (
    datei     TEXT PRIMARY KEY,
    boot_id   TEXT NOT NULL,
    gesehen   TEXT NOT NULL
);
"""

# Zustand für Startseite und /api/upload-status
zustand = {
    "aktiv": False,          # lädt diese Box automatisch hoch (eigener Schlüssel)?
    "fotobox": None,
    "online": False,
    "zu_hause": False,
    "letzte_pruefung": None,
    "zuletzt_hochgeladen": None,
    "sitzung": {"hochgeladen": 0, "fehler": 0, "netz": 0},
    "zaehler": {},
    "offen": 0,
    "meldung": "Startet …",
}
jetzt = threading.Event()   # «Jetzt hochladen» von der Startseite
_fehler = {}                # datei -> Anzahl Fehlschläge in diesem Lauf
_offen_seit = None          # seit wann warten Fotos (monotonic), None = keine


def _db(db_path):
    db = sqlite3.connect(str(db_path), timeout=30)
    db.executescript(_SCHEMA)
    return db


def _jetzt_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fotodateien(config):
    ordner = config.get("photo_path", "")
    endungen = tuple(config.get("supported_extensions", [".jpg", ".jpeg", ".png"]))
    if not ordner or not os.path.isdir(ordner):
        return ordner, []
    return ordner, [d for d in os.listdir(ordner)
                    if d.lower().endswith(endungen) and os.path.isfile(os.path.join(ordner, d))]


def _zuordnen(db, config, sitzung):
    ordner, dateien = _fotodateien(config)
    bekannt = dict(db.execute("SELECT datei, boot_id FROM foto_sitzung").fetchall())
    neu = neue_zuordnungen(bekannt, dateien, sitzung)
    if neu:
        db.executemany("INSERT OR IGNORE INTO foto_sitzung (datei, boot_id, gesehen) VALUES (?, ?, ?)",
                       [(d, s, _jetzt_text()) for d, s in neu.items()])
        db.commit()
    return len(neu)


def offene_fotos(config_path, db_path, event_id, offene_events):
    """Wie viele Fotos warten noch auf den Upload zu diesem Event (gleiche
    Regeln wie der Upload: nach Sitzung, ohne Probebilder)?"""
    config = load_config(config_path)
    db = _db(db_path)
    try:
        ordner = config.get("photo_path", "")
        fotos = {d: s for d, s in db.execute("SELECT datei, boot_id FROM foto_sitzung").fetchall()
                 if os.path.isfile(os.path.join(ordner, d))}
        sitzungen = {r[0]: {"probe": bool(r[1]), "event_id": r[2], "umgebung": r[3]}
                     for r in db.execute("SELECT boot_id, probe, event_id, umgebung FROM sitzungen")}
        plan, _ = plane_uploads(fotos, sitzungen, config.get("active_environment"),
                                lambda d, e: is_uploaded(db, os.path.join(ordner, d), e), set(offene_events))
        return sum(1 for _, e in plan if e == int(event_id))
    finally:
        db.close()


def _wechsel_zu_hause(config_path, db_path, state_path, config, events):
    """Zu Hause im Betrieb, wenn nichts mehr auf den Upload wartet: Ist das
    aktive Event vorbei und ein neueres fällig, selbst wechseln und pibooth neu
    starten (pibooth liest Vorlage und Fotoanzahl nur beim Start). Beim Kunden
    nie; dort wechselt die Box nur beim Einschalten."""
    aktiv = lade_aktiv(state_path)
    umgebung = config.get("active_environment")
    event, behalten, grund = waehle_event(aktiv, events, datetime.now().date(), 0, umgebung, True)
    if event is None or behalten:
        return None
    ok, res = aktiviere_event(config, int(event["id"]), state_path, "automatisch")
    if not ok:
        return f"Wechsel zu Event {event['id']} fehlgeschlagen: {res}"
    sitzung_event_setzen(config_path, db_path, state_path)
    neustart = pibooth_neu_starten() if pibooth_laeuft() else "pibooth lief nicht"
    return f"Zu Hause auf «{res.get('event_name')}» ({res.get('event_date')}) gewechselt, {grund}; {neustart}."


def sitzung_starten(config_path, db_path, state_path):
    """Beim Start des Uploaders, bevor pibooth startet: Sitzung anlegen und die
    Fotos, die schon da sind, der richtigen Sitzung zuordnen."""
    config = load_config(config_path)
    db = _db(db_path)
    try:
        b = boot_id()
        vorhanden = db.execute("SELECT 1 FROM sitzungen WHERE boot_id = ?", (b,)).fetchone()
        vorige = db.execute("SELECT boot_id FROM sitzungen ORDER BY nr DESC LIMIT 1").fetchone()
        ziel = erste_sitzung_beim_start(not vorhanden, vorige[0] if vorige else None)
        if not vorhanden:
            nr = (db.execute("SELECT COALESCE(MAX(nr), 0) FROM sitzungen").fetchone()[0] or 0) + 1
            db.execute("INSERT INTO sitzungen (boot_id, nr, beginn) VALUES (?, ?, ?)", (b, nr, _jetzt_text()))
            db.commit()
        n = _zuordnen(db, config, ziel or b)
        print(f"[HOCHLADEN] Sitzung {b[:8]} ({'neu' if not vorhanden else 'läuft schon'}), "
              f"{n} vorhandene Fotos zugeordnet zu {(ziel or b)[:12]}")
        _probe_pruefen(db, config_path, b, state_path)
    finally:
        db.close()


def sitzung_event_setzen(config_path, db_path, state_path):
    """Hält fest, welches Event in der laufenden Sitzung aktiv ist (nach der
    Eventwahl beim Start und nach jedem Aktivieren oder Abwählen von Hand)."""
    config = load_config(config_path)
    event = lade_aktiv(state_path)
    db = _db(db_path)
    try:
        db.execute("UPDATE sitzungen SET event_id = ?, umgebung = ? WHERE boot_id = ?",
                   (int(event["id"]) if event else None, config.get("active_environment"), boot_id()))
        db.commit()
        _probe_pruefen(db, config_path, boot_id(), state_path)
    finally:
        db.close()


def _probe_pruefen(db, config_path, b, state_path):
    """Setzt die Probe-Markierung der Sitzung (bleibt gesetzt, einmal zu Hause
    heisst: ganze Sitzung Probe)."""
    heimnetze = load_raw_config(config_path).get("heimnetze", [])
    zu_hause = heimnetz_verbunden(aktive_verbindungen(), heimnetze)
    zustand["zu_hause"] = zu_hause
    event = lade_aktiv(state_path)
    probe = ist_probe(b, zu_hause, bool(heimnetze), (event or {}).get("_activated_boot_id", ""))
    if probe:
        db.execute("UPDATE sitzungen SET probe = 1 WHERE boot_id = ?", (b,))
        db.commit()


DRUCKER_USB = {"1452:9201": "DNP-QW410", "1343:0005": "DNP-DSRX1"}


def _drucker_text(config):
    """«DNP-QW410 angeschlossen, bereit» oder «kein Drucker angeschlossen»."""
    try:
        usb = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        usb = ""
    dran = [name for kennung, name in DRUCKER_USB.items() if kennung in usb]
    if not dran:
        return "kein Drucker angeschlossen"
    name = dran[0]
    try:
        lp = subprocess.run(["lpstat", "-p", name], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        lp = ""
    if "disabled" in lp:
        zustand = "Warteschlange gestoppt"
    elif "printing" in lp:
        zustand = "druckt"
    elif "idle" in lp:
        zustand = "bereit"
    else:
        zustand = "Zustand unbekannt"
    return f"{name} angeschlossen, {zustand}"


def _kamera_text():
    """Name der angeschlossenen Kamera aus lsusb, sonst ""."""
    try:
        usb = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for zeile in usb.splitlines():
        teile = zeile.split("ID ", 1)
        if len(teile) == 2 and (teile[1].startswith(KAMERA_USB) or "Camera" in teile[1]):
            return teile[1][10:].strip()[:60]
    return ""


def _zustand_sammeln(config, state_path, zaehler, offen, ruhend):
    ordner = config.get("photo_path", "") or str(Path.home())
    try:
        frei = shutil.disk_usage(ordner).free // (1024 * 1024)
    except OSError:
        frei = None
    try:
        laufzeit = int(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        laufzeit = None
    stand_datei = Path(__file__).resolve().parent / ".deployed"
    stand = stand_datei.read_text().strip() if stand_datei.exists() else "unbekannt"
    netze = [n for n in aktive_verbindungen() if n not in ("lo", "tailscale0")]
    aktiv = lade_aktiv(state_path)
    _, dateien = _fotodateien(config)
    daten = {
        "stand": stand,
        "umgebung": config.get("active_environment"),
        "event_id": int(aktiv["id"]) if aktiv else None,
        "fotos_gesamt": len(dateien),
        "offen": offen,
        "probe": zaehler.get("probe", 0),
        "ohne_event": zaehler.get("ohne_event", 0),
        "event_zu": zaehler.get("event_zu", 0),
        "hochgeladen_sitzung": zustand["sitzung"]["hochgeladen"],
        "fehler_sitzung": zustand["sitzung"]["fehler"],
        "netz_abbrueche_sitzung": zustand["sitzung"]["netz"],
        "ruhend": ruhend,
        "speicher_frei_mb": frei,
        "laufzeit_s": laufzeit,
        "drucker": _drucker_text(config),
        "kamera": _kamera_text(),
        "pibooth": pibooth_laeuft(),
        "offen_seit_min": int((time.monotonic() - _offen_seit) // 60) if _offen_seit is not None else 0,
        "netz": ", ".join(netze)[:60],
        "zu_hause": zustand.get("zu_hause", False),
        "meldung": re.sub(r"\s+", " ", zustand.get("meldung", ""))[:300],
    }
    daten["kamera_da"] = bool(daten["kamera"])
    return {k: v for k, v in daten.items() if v is not None}


def melde_zustand(config, daten):
    """Schickt das Lebenszeichen an den Shop (POST /api/events/zustand)."""
    try:
        resp = requests.post(_api_url(config, "/api/events/zustand"), headers=_api_headers(config),
                             json=daten, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            print(f"[ZUSTAND] Shop antwortet {resp.status_code}: {resp.text[:120]}")
        return resp.status_code == 200
    except requests.RequestException as e:
        print(f"[ZUSTAND] nicht gemeldet: {type(e).__name__}")
        return False


def _foto_hochladen(config, event_id, pfad):
    """Lädt ein Foto hoch. Gibt (art, meldung) zurück, art aus upload_ergebnis():
    «ok», «netz» (nicht zählen, später wieder) oder «abgelehnt»."""
    name = os.path.basename(pfad)
    try:
        with open(pfad, "rb") as f:
            resp = requests.post(_api_url(config, f"/api/events/{event_id}/photos"), headers=_api_headers(config),
                                 files={"photo": (name, f)}, timeout=UPLOAD_ZEITLIMIT_SEKUNDEN)
    except requests.RequestException as e:
        art = upload_ergebnis(None, False, type(e).__name__)
        print(f"[UPLOAD] {name}: {type(e).__name__} ({art})")
        return art, type(e).__name__
    except OSError as e:
        print(f"[UPLOAD] {name}: Datei nicht lesbar: {e}")
        return "abgelehnt", str(e)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    art = upload_ergebnis(resp.status_code, bool(data.get("success")))
    if art != "ok":
        print(f"[UPLOAD] {name}: HTTP {resp.status_code} {data.get('error', '')} ({art})")
    return art, data.get("error") or f"HTTP {resp.status_code}"


def _events_der_box(config):
    resp = requests.get(_api_url(config, "/api/events/active"), headers=_api_headers(config), timeout=REQUEST_TIMEOUT)
    data = resp.json()
    if resp.status_code != 200 or not data.get("success"):
        raise RuntimeError(data.get("error", f"HTTP {resp.status_code}"))
    return data.get("fotobox"), data.get("events", [])


def durchlauf(config_path, db_path, state_path, cache):
    global _offen_seit
    config = load_config(config_path)
    db = _db(db_path)  # dieselbe Datei wie uploaded_photos (init_db beim Start)
    upload_db = db
    try:
        b = boot_id()
        _zuordnen(db, config, b)
        _probe_pruefen(db, config_path, b, state_path)
        zustand["letzte_pruefung"] = datetime.now().strftime("%d.%m. %H:%M")

        if not config.get("api_key"):
            zustand.update(aktiv=False, meldung="Kein API-Schlüssel eingetragen.")
            return

        if time.monotonic() - cache.get("zeit", -1e9) > EVENTS_ALLE_SEKUNDEN or jetzt.is_set():
            try:
                fotobox, events = _events_der_box(config)
                cache.update(zeit=time.monotonic(), fotobox=fotobox, events=events, umgebung=config.get("active_environment"),
                             melden=True)
                zustand["online"] = True
            except (requests.RequestException, ValueError, RuntimeError) as e:
                zustand.update(online=False, meldung=f"Shop nicht erreichbar ({type(e).__name__}); nächster Versuch in einer Minute.")
                cache["zeit"] = time.monotonic() - EVENTS_ALLE_SEKUNDEN + 60
                return
        if cache.get("umgebung") != config.get("active_environment"):
            cache.clear()   # Umgebung gewechselt: beim nächsten Durchlauf neu fragen
            return

        zustand["fotobox"] = cache.get("fotobox")
        if not cache.get("fotobox"):
            zustand.update(aktiv=False, meldung="Gemeinsamer Schlüssel: Hochladen wie bisher von Hand.")
            return
        zustand["aktiv"] = True

        offene = {int(e["id"]) for e in cache.get("events", [])}
        aktiv = lade_aktiv(state_path)
        hinweis = ""
        if aktiv and aktiv.get("_environment") == config.get("active_environment") and int(aktiv["id"]) not in offene:
            hinweis = " Das aktive Event nimmt der Shop nicht mehr an (abgeschlossen?); beim nächsten Start wählt die Box neu."

        ordner = config.get("photo_path", "")
        # nur Fotos, die noch auf der Box liegen (gelöschte bleiben in der Tabelle, zählen aber nicht)
        fotos = {d: s for d, s in db.execute("SELECT datei, boot_id FROM foto_sitzung").fetchall()
                 if os.path.isfile(os.path.join(ordner, d))}
        sitzungen = {r[0]: {"probe": bool(r[1]), "event_id": r[2], "umgebung": r[3]}
                     for r in db.execute("SELECT boot_id, probe, event_id, umgebung FROM sitzungen")}

        def schon(datei, event_id):
            pfad = os.path.join(ordner, datei)
            return not os.path.isfile(pfad) or is_uploaded(upload_db, pfad, event_id)

        plan, zaehler = plane_uploads(fotos, sitzungen, config.get("active_environment"), schon, offene)
        plan = [(d, e) for d, e in plan if _fehler.get(d, 0) < FEHLER_BIS_PAUSE]
        zustand["zaehler"] = zaehler
        zustand["offen"] = len(plan)

        geladen = 0
        for datei, event_id in plan[:HOECHSTENS_JE_DURCHLAUF]:
            pfad = os.path.join(ordner, datei)
            art, meldung = _foto_hochladen(config, event_id, pfad)
            if art == "ok":
                mark_uploaded(upload_db, pfad, event_id)
                geladen += 1
                zustand["sitzung"]["hochgeladen"] += 1
                zustand["zuletzt_hochgeladen"] = datetime.now().strftime("%d.%m. %H:%M")
                _fehler.pop(datei, None)
            elif art == "netz":
                # langsames oder unterbrochenes Netz: kein Fehler des Fotos, im nächsten Durchlauf wieder
                zustand["sitzung"]["netz"] += 1
                break
            else:
                _fehler[datei] = _fehler.get(datei, 0) + 1
                zustand["sitzung"]["fehler"] += 1
        zustand["offen"] = max(0, len(plan) - geladen)
        # Zu Hause: fälligen Wechsel auf das nächste Event gleich vornehmen (Abfrage alle 10 Minuten
        # oder sobald in diesem Durchlauf hochgeladen wurde)
        if zustand.get("zu_hause") and (cache.get("melden") or geladen) and zustand["offen"] == 0:
            wechsel = _wechsel_zu_hause(config_path, db_path, state_path, config, cache.get("events", []))
            if wechsel:
                print(f"[AUTO] {wechsel}")
                hinweis = " " + wechsel
        if zustand["offen"] and _offen_seit is None:
            _offen_seit = time.monotonic()
        elif not zustand["offen"]:
            _offen_seit = None
        ruhend = sum(1 for n in _fehler.values() if n >= FEHLER_BIS_PAUSE)
        teile = [f"{cache['fotobox']}: {geladen} hochgeladen" if geladen else f"{cache['fotobox']}: nichts Neues"]
        if zustand["offen"]:
            teile.append(f"{zustand['offen']} warten")
        if zaehler.get("probe"):
            teile.append(f"{zaehler['probe']} Probebilder bleiben auf der Box")
        if ruhend:
            teile.append(f"{ruhend} Fotos nach {FEHLER_BIS_PAUSE} Fehlern pausiert (Uploader neu starten)")
        zustand["meldung"] = ", ".join(teile) + "." + hinweis

        # Lebenszeichen an den Shop: alle 2 Minuten, nach jeder Abfrage der Events
        # und wenn in diesem Durchlauf etwas hochgeladen wurde
        faellig = time.monotonic() - cache.get("gemeldet", -1e9) >= ZUSTAND_ALLE_SEKUNDEN
        if cache.pop("melden", False) or geladen or faellig:
            if melde_zustand(config, _zustand_sammeln(config, state_path, zaehler, zustand["offen"], ruhend)):
                cache["gemeldet"] = time.monotonic()
    finally:
        db.close()


def schleife(config_path, db_path, state_path):
    cache = {}
    while True:
        try:
            durchlauf(config_path, db_path, state_path, cache)
        except Exception as e:  # die Schleife darf nie sterben
            zustand["meldung"] = f"Fehler im Durchlauf: {e}"
            print(f"[HOCHLADEN] FEHLER: {e}")
        jetzt.clear()
        intervall = max(30, int(load_config(config_path).get("check_interval", 60) or 60))
        jetzt.wait(intervall)
