"""Welches Event soll die Box beim Start aktivieren?

Reine Funktion ohne Netz und Dateien, damit sie sich testen lässt
(tests/test_eventwahl.py). Die Liste kommt vom Shop und enthält mit dem
eigenen Schlüssel einer Box nur deren geplante und aktive Events.

Regeln (PLAN-fotobox-ablauf.md, Schritt 2; ergänzt am 29.11.2026):
1. Das aktive Event bleibt, solange der Shop es noch führt und es heute oder
   später stattfindet.
2. Es bleibt auch nach dem Event-Tag, solange auf der Box noch Fotos dafür
   liegen, die nicht hochgeladen sind. Sonst landeten die Fotos des letzten
   Events nirgends, wenn schon das nächste gebucht ist.
3. Beim Kunden (nicht im Heimnetz) bleibt es bis zum Mietende: Schaltet der
   Kunde die Box nach dem Event-Tag aus und ein, darf sie nicht schon das
   nächste Event nehmen. Zu Hause gilt das nicht, damit eine früh
   zurückgebrachte Box gleich für das nächste Event bereit ist.
4. Sonst das nächste Event der Box (frühestes Datum ab heute).
5. Gibt es keins, bleibt das bisherige, solange der Shop es noch führt.
6. Sonst kein Event.
Ein aktives Event aus einer anderen Umgebung (Produktiv/Test) gilt als
unbekannt, weil die Event-IDs der Umgebungen nichts miteinander zu tun haben.
"""

from datetime import date


def _datum(event):
    try:
        return date.fromisoformat(str(event.get("event_date", ""))[:10])
    except ValueError:
        return None


def _mietende(event):
    try:
        return date.fromisoformat(str(event.get("mietende") or "")[:10])
    except ValueError:
        return _datum(event)


def waehle_event(aktuell, events, heute, offene_fotos, umgebung, zu_hause=True):
    """Gibt (event, behalten, grund) zurück.

    aktuell:      bisher aktives Event (dict aus active_event.json) oder None
    events:       Events der Box vom Shop (dicts mit id, event_date, event_name)
    heute:        datetime.date
    offene_fotos: Anzahl nicht hochgeladener Fotos des bisherigen Events
    umgebung:     aktive Umgebung des Uploaders ("production" oder "test")
    zu_hause:     ist die Box mit einem Heimnetz verbunden? (Regel 3; ohne
                  Angabe wie zu Hause, also ohne Schutz bis Mietende)

    event ist das Event aus der Shop-Liste (oder None), behalten ist True, wenn
    es das bisherige ist.
    """
    nach_id = {int(e["id"]): e for e in events if e.get("id") is not None}

    bisher = None
    if aktuell and aktuell.get("id") is not None:
        if aktuell.get("_environment") == umgebung and int(aktuell["id"]) in nach_id:
            bisher = nach_id[int(aktuell["id"])]

    if bisher is not None:
        tag = _datum(bisher)
        if tag is not None and tag >= heute:
            return bisher, True, "bleibt: Event ist heute oder später"
        if offene_fotos > 0:
            return bisher, True, "bleibt: %d Fotos noch nicht hochgeladen" % offene_fotos
        ende = _mietende(bisher)
        if not zu_hause and ende is not None and ende >= heute:
            return bisher, True, "bleibt: Miete läuft bis %s (Box nicht im Heimnetz)" % ende.strftime("%d.%m.")

    kommende = [e for e in nach_id.values() if _datum(e) is not None and _datum(e) >= heute]
    kommende.sort(key=lambda e: (_datum(e), int(e["id"])))
    if kommende:
        naechstes = kommende[0]
        if bisher is not None and int(naechstes["id"]) == int(bisher["id"]):
            return bisher, True, "bleibt: nächstes Event der Box"
        return naechstes, False, "nächstes Event der Box"

    if bisher is not None:
        return bisher, True, "bleibt: kein neueres Event"
    return None, False, "kein Event für diese Box"
