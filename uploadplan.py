"""Welche Fotos lädt die Box zu welchem Event hoch?

Reine Funktionen ohne Netz und Dateien (Tests in tests/test_uploadplan.py).

Jedes Foto gehört zu der Sitzung (Einschalten bis Ausschalten, erkannt an der
Boot-ID), in der es zum ersten Mal auf der Box lag. Jede Sitzung kennt das
Event, das in ihr aktiv war, und ob sie eine Probe-Sitzung war:

- Probe-Sitzung, wenn die Box dabei mit einem Heimnetz verbunden war
  (config.json «heimnetze»): Patrick richtet die Box immer zu Hause ein,
  Fotos von dort sind Probebilder und bleiben auf der Box.
- Ist kein Heimnetz eingetragen, gilt als Probe-Sitzung die Sitzung, in der das
  Event aktiviert wurde (Rückfall).

Hochgeladen wird jedes Foto genau zu dem Event seiner Sitzung, nie zu einem
später gewählten. Fotos aus der Zeit vor der Automatik gehören zu keiner
Sitzung mit Event und werden nie automatisch hochgeladen.
"""

VOR_AUTOMATIK = "vor-automatik"


def neue_zuordnungen(bekannt, dateien, sitzung):
    """Ordnet Dateien, die noch keiner Sitzung gehören, der Sitzung zu.

    bekannt: dict datei -> boot_id; dateien: Dateinamen im Fotoordner.
    Gibt dict der neuen Zuordnungen zurück.
    """
    return {d: sitzung for d in dateien if d not in bekannt}


def erste_sitzung_beim_start(sitzung_neu, vorige_sitzung):
    """Zu welcher Sitzung gehören Fotos, die beim Start des Uploaders schon
    da sind, aber noch keiner Sitzung zugeordnet?

    Ist die Sitzung neu (Box frisch gestartet), stammen sie aus der vorigen:
    pibooth startet erst, wenn der Uploader bereit ist, in der neuen Sitzung
    gibt es also noch keine Fotos. Gibt es keine vorige Sitzung (erster Lauf
    der Automatik), gehören sie zu «vor-automatik».
    Ist die Sitzung nicht neu (nur der Uploader neu gestartet), gehören sie
    zur laufenden Sitzung; das gibt dann None zurück.
    """
    if not sitzung_neu:
        return None
    return vorige_sitzung or VOR_AUTOMATIK


def ist_probe(sitzung, heimnetz_verbunden, heimnetze_eingetragen, aktivierungs_boot_id):
    """Probe-Sitzung? sitzung ist die Boot-ID."""
    if heimnetze_eingetragen:
        return bool(heimnetz_verbunden)
    return bool(aktivierungs_boot_id) and sitzung == aktivierungs_boot_id


def plane_uploads(fotos, sitzungen, umgebung, schon_hochgeladen, offene_events):
    """Plant die Uploads.

    fotos:             dict datei -> boot_id
    sitzungen:         dict boot_id -> {"event_id": int|None, "umgebung": str|None, "probe": bool}
    umgebung:          aktive Umgebung des Uploaders
    schon_hochgeladen: Funktion (datei, event_id) -> bool
    offene_events:     Menge der Event-IDs, die der Shop für diese Box noch annimmt

    Gibt (plan, zaehler) zurück: plan ist eine Liste (datei, event_id) in
    Dateinamen-Reihenfolge, zaehler ein dict mit probe, ohne_event,
    hochgeladen, event_zu.
    """
    plan = []
    zaehler = {"probe": 0, "ohne_event": 0, "hochgeladen": 0, "event_zu": 0}
    for datei in sorted(fotos):
        s = sitzungen.get(fotos[datei])
        if not s or s.get("event_id") is None or s.get("umgebung") != umgebung:
            zaehler["ohne_event"] += 1
            continue
        event_id = int(s["event_id"])
        if s.get("probe"):
            zaehler["probe"] += 1
            continue
        if schon_hochgeladen(datei, event_id):
            zaehler["hochgeladen"] += 1
            continue
        if event_id not in offene_events:
            zaehler["event_zu"] += 1
            continue
        plan.append((datei, event_id))
    return plan, zaehler


def heimnetz_verbunden(aktive_verbindungen, heimnetze):
    """Ist eine der aktiven NetworkManager-Verbindungen ein Heimnetz?"""
    namen = {n.strip() for n in heimnetze if n and n.strip()}
    return any(v.strip() in namen for v in aktive_verbindungen)


# Ergebnis eines Uploads: Netzprobleme sind keine Fehler des Fotos. Sie
# werden nicht gezählt und pausieren nichts; die Box versucht es im nächsten
# Durchlauf wieder (am Event über Mobilfunk, sonst zu Hause über das WLAN).
NETZ_AUSNAHMEN = {"ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "ChunkedEncodingError",
                  "SSLError", "ProxyError", "RemoteDisconnected", "ProtocolError"}
VORUEBERGEHEND = {408, 429, 500, 502, 503, 504}


def upload_ergebnis(status_code, erfolg, ausnahme=None):
    """«ok», «netz» (nicht zählen, später wieder) oder «abgelehnt» (zählt als Fehler).

    status_code: HTTP-Status oder None, erfolg: «success» aus der Antwort,
    ausnahme: Name der Ausnahme von requests oder None.
    """
    if ausnahme is not None:
        return "netz" if ausnahme in NETZ_AUSNAHMEN else "abgelehnt"
    if status_code == 200 and erfolg:
        return "ok"
    if status_code in VORUEBERGEHEND:
        return "netz"
    return "abgelehnt"
