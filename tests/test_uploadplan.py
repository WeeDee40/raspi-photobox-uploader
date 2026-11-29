"""Tests des Upload-Plans. Aufruf: python3 -m unittest discover -s tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from uploadplan import (  # noqa: E402
    VOR_AUTOMATIK,
    erste_sitzung_beim_start,
    heimnetz_verbunden,
    ist_probe,
    neue_zuordnungen,
    plane_uploads,
    upload_ergebnis,
)

NIE = lambda datei, event_id: False  # noqa: E731


class ZuordnungTest(unittest.TestCase):

    def test_nur_neue_dateien(self):
        neu = neue_zuordnungen({"a.jpg": "boot1"}, ["a.jpg", "b.jpg"], "boot2")
        self.assertEqual(neu, {"b.jpg": "boot2"})

    def test_frischer_start_ordnet_der_vorigen_sitzung_zu(self):
        self.assertEqual(erste_sitzung_beim_start(True, "boot1"), "boot1")

    def test_erster_lauf_der_automatik(self):
        self.assertEqual(erste_sitzung_beim_start(True, None), VOR_AUTOMATIK)

    def test_nur_uploader_neu_gestartet(self):
        self.assertIsNone(erste_sitzung_beim_start(False, "boot1"))


class ProbeTest(unittest.TestCase):

    def test_heimnetz_entscheidet(self):
        self.assertTrue(ist_probe("boot2", True, True, "boot1"))
        self.assertFalse(ist_probe("boot1", False, True, "boot1"))  # aktiviert, aber nicht zu Hause

    def test_rueckfall_ohne_heimnetz_aktivierungssitzung(self):
        self.assertTrue(ist_probe("boot1", False, False, "boot1"))
        self.assertFalse(ist_probe("boot2", False, False, "boot1"))
        self.assertFalse(ist_probe("boot2", False, False, ""))

    def test_heimnetz_erkennen(self):
        self.assertTrue(heimnetz_verbunden(["Starlink Längimoos", "netplan-eth0"], ["Starlink Längimoos"]))
        self.assertFalse(heimnetz_verbunden(["Gast-WLAN Kunde"], ["Starlink Längimoos"]))
        self.assertFalse(heimnetz_verbunden(["netplan-eth0"], []))
        self.assertFalse(heimnetz_verbunden([""], ["", " "]))


class PlanTest(unittest.TestCase):

    def setUp(self):
        self.sitzungen = {
            "zuhause": {"event_id": 13, "umgebung": "production", "probe": True},
            "kunde1": {"event_id": 13, "umgebung": "production", "probe": False},
            "kunde2": {"event_id": 13, "umgebung": "production", "probe": False},
            "heimkehr": {"event_id": 13, "umgebung": "production", "probe": True},
            "naechstes": {"event_id": 15, "umgebung": "production", "probe": False},
            "ohne": {"event_id": None, "umgebung": "production", "probe": False},
            "test": {"event_id": 13, "umgebung": "test", "probe": False},
        }

    def test_probebilder_bleiben_echte_gehen_zum_event_ihrer_sitzung(self):
        fotos = {"p1.jpg": "zuhause", "e1.jpg": "kunde1", "e2.jpg": "kunde2", "n1.jpg": "naechstes"}
        plan, z = plane_uploads(fotos, self.sitzungen, "production", NIE, {13, 15})
        self.assertEqual(plan, [("e1.jpg", 13), ("e2.jpg", 13), ("n1.jpg", 15)])
        self.assertEqual(z["probe"], 1)

    def test_alte_fotos_ohne_sitzung_nie(self):
        fotos = {"alt.jpg": VOR_AUTOMATIK, "x.jpg": "ohne"}
        plan, z = plane_uploads(fotos, self.sitzungen, "production", NIE, {13})
        self.assertEqual(plan, [])
        self.assertEqual(z["ohne_event"], 2)

    def test_andere_umgebung_nie(self):
        plan, z = plane_uploads({"t.jpg": "test"}, self.sitzungen, "production", NIE, {13})
        self.assertEqual(plan, [])
        self.assertEqual(z["ohne_event"], 1)

    def test_schon_hochgeladen(self):
        plan, z = plane_uploads({"e1.jpg": "kunde1", "e2.jpg": "kunde1"}, self.sitzungen, "production",
                                lambda d, e: d == "e1.jpg", {13})
        self.assertEqual(plan, [("e2.jpg", 13)])
        self.assertEqual(z["hochgeladen"], 1)

    def test_abgeschlossenes_event_nimmt_nichts_mehr(self):
        plan, z = plane_uploads({"e1.jpg": "kunde1"}, self.sitzungen, "production", NIE, {15})
        self.assertEqual(plan, [])
        self.assertEqual(z["event_zu"], 1)


class UploadErgebnisTest(unittest.TestCase):

    def test_ok(self):
        self.assertEqual(upload_ergebnis(200, True), "ok")

    def test_netzprobleme_zaehlen_nicht(self):
        for a in ("ConnectionError", "ReadTimeout", "ConnectTimeout", "ChunkedEncodingError", "SSLError"):
            self.assertEqual(upload_ergebnis(None, False, a), "netz", a)
        for code in (502, 503, 504, 429, 408, 500):
            self.assertEqual(upload_ergebnis(code, False), "netz", code)

    def test_ablehnung_zaehlt(self):
        for code in (400, 403, 404, 413, 415):
            self.assertEqual(upload_ergebnis(code, False), "abgelehnt", code)
        self.assertEqual(upload_ergebnis(200, False), "abgelehnt")
        self.assertEqual(upload_ergebnis(None, False, "FileNotFoundError"), "abgelehnt")


if __name__ == "__main__":
    unittest.main()
