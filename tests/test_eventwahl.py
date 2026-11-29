"""Tests der Eventwahl. Aufruf: python3 -m unittest discover -s tests"""

import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eventwahl import waehle_event  # noqa: E402

HEUTE = date(2026, 12, 2)


def ev(i, tag, name=None):
    return {"id": i, "event_date": tag, "event_name": name or "Event %d" % i}


def aktiv(i, umgebung="production"):
    return {"id": i, "_environment": umgebung}


class EventwahlTest(unittest.TestCase):

    def test_ohne_bisheriges_naechstes_event(self):
        e, behalten, _ = waehle_event(None, [ev(14, "2026-12-20"), ev(13, "2026-12-04")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 13)
        self.assertFalse(behalten)

    def test_bisheriges_bleibt_bis_zum_event(self):
        e, behalten, _ = waehle_event(aktiv(13), [ev(13, "2026-12-04"), ev(15, "2026-12-03")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 13)
        self.assertTrue(behalten)

    def test_nach_dem_event_mit_offenen_fotos_bleibt_es(self):
        # Box kommt nach Event 13 heim, Event 15 ist schon gebucht
        e, behalten, grund = waehle_event(aktiv(13), [ev(13, "2026-12-01"), ev(15, "2026-12-10")], HEUTE, 112, "production")
        self.assertEqual(e["id"], 13)
        self.assertTrue(behalten)
        self.assertIn("112", grund)

    def test_nach_dem_event_alles_hochgeladen_naechstes(self):
        e, behalten, _ = waehle_event(aktiv(13), [ev(13, "2026-12-01"), ev(15, "2026-12-10")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 15)
        self.assertFalse(behalten)

    def test_abgeschlossenes_event_faellt_weg(self):
        # Event 13 ist im Shop abgeschlossen und darum nicht mehr in der Liste
        e, behalten, _ = waehle_event(aktiv(13), [ev(15, "2026-12-10")], HEUTE, 5, "production")
        self.assertEqual(e["id"], 15)
        self.assertFalse(behalten)

    def test_kein_neueres_event_bisheriges_bleibt(self):
        e, behalten, _ = waehle_event(aktiv(13), [ev(13, "2026-12-01")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 13)
        self.assertTrue(behalten)

    def test_nichts_da(self):
        e, behalten, grund = waehle_event(aktiv(13), [], HEUTE, 0, "production")
        self.assertIsNone(e)
        self.assertFalse(behalten)
        self.assertIn("kein Event", grund)

    def test_andere_umgebung_gilt_als_unbekannt(self):
        # Fotobox 2 hatte Produktiv-Event 12 aktiv; in der Testumgebung gibt es auch eine 12
        e, behalten, _ = waehle_event(aktiv(12, "production"), [ev(12, "2026-09-18"), ev(20, "2026-12-05")], HEUTE, 3, "test")
        self.assertEqual(e["id"], 20)
        self.assertFalse(behalten)

    def test_altes_aktives_event_ohne_umgebung_gilt_als_unbekannt(self):
        e, behalten, _ = waehle_event({"id": 12}, [ev(12, "2026-12-05")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 12)
        self.assertFalse(behalten)  # wird neu aktiviert und bekommt die Umgebung

    def test_gleiches_datum_kleinere_id_zuerst(self):
        e, _, _ = waehle_event(None, [ev(21, "2026-12-05"), ev(20, "2026-12-05")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 20)

    def test_kaputtes_datum_wird_uebergangen(self):
        e, _, _ = waehle_event(None, [ev(30, ""), ev(31, "2026-12-05")], HEUTE, 0, "production")
        self.assertEqual(e["id"], 31)

    def test_ids_als_text(self):
        e, behalten, _ = waehle_event({"id": "13", "_environment": "test"}, [{"id": "13", "event_date": "2026-12-04"}], HEUTE, 0, "test")
        self.assertEqual(int(e["id"]), 13)
        self.assertTrue(behalten)


class MietendeTest(unittest.TestCase):
    """Miete Fr 04.12. bis Mo 07.12., Event-Datum 04.12., nächstes Event der Box am 12.12."""

    def setUp(self):
        self.events = [dict(ev(13, "2026-12-04"), mietende="2026-12-07"), dict(ev(15, "2026-12-12"), mietende="2026-12-14")]

    def test_beim_kunden_bis_mietende(self):
        # Sa 05.12. beim Kunden neu eingeschaltet, alles hochgeladen: bleibt bei 13
        e, behalten, grund = waehle_event(aktiv(13), self.events, date(2026, 12, 5), 0, "production", zu_hause=False)
        self.assertEqual(e["id"], 13)
        self.assertTrue(behalten)
        self.assertIn("Miete", grund)

    def test_beim_kunden_nach_mietende_naechstes(self):
        e, behalten, _ = waehle_event(aktiv(13), self.events, date(2026, 12, 8), 0, "production", zu_hause=False)
        self.assertEqual(e["id"], 15)
        self.assertFalse(behalten)

    def test_frueh_zurueck_zu_hause_naechstes(self):
        # Sa 05.12. zu Hause, alles hochgeladen: gleich bereit für das nächste Event
        e, behalten, _ = waehle_event(aktiv(13), self.events, date(2026, 12, 5), 0, "production", zu_hause=True)
        self.assertEqual(e["id"], 15)
        self.assertFalse(behalten)

    def test_frueh_zurueck_zu_hause_mit_offenen_fotos_bleibt(self):
        e, behalten, _ = waehle_event(aktiv(13), self.events, date(2026, 12, 5), 4, "production", zu_hause=True)
        self.assertEqual(e["id"], 13)
        self.assertTrue(behalten)

    def test_ohne_mietende_gilt_event_datum(self):
        events = [ev(13, "2026-12-04"), ev(15, "2026-12-12")]
        e, _, _ = waehle_event(aktiv(13), events, date(2026, 12, 5), 0, "production", zu_hause=False)
        self.assertEqual(e["id"], 15)


if __name__ == "__main__":
    unittest.main()
