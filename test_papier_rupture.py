"""Tests v1.0.28.34/36 : ecran de rupture a SEUIL_PAPIER_RUPTURE (5) feuilles restantes (au lieu de 0).

Exerce le vrai alertes_monitor.verifier_alertes(), Supabase mocke.
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from monitoring.alertes import alertes_monitor as am

EN_VEILLE = 0x10001
FIN_PAPIER = 0x10008


def _heartbeat(feuilles, status=EN_VEILLE, dll="Cx2Stat64.dll", ouvertes=(), rejouee=False):
    """Un passage de verifier_alertes. Retourne (creees, resolus)."""
    creees, resolus = [], []
    donnees = {
        "imprimante_statut_code": status,
        "imprimante_statut": "En veille",
        "feuilles_restantes": feuilles,
        "imprimante_dll": dll,
        "appareil_connecte": True,
        "dslrbooth_running": True,
        "cash_interface_running": True,
        "disque_libre_go": 100.0,
        "ssid_wifi": "wifi",
    }
    if rejouee:
        donnees["_lecture_rejouee"] = True
    with patch.object(am, "verifier_kapsule_heartbeat"), \
         patch("monitoring.photo_app.is_kapsule_borne", return_value=False), \
         patch.object(am, "_est_dans_horaires", return_value=True), \
         patch.object(am, "_alerte_deja_ouverte", side_effect=lambda b, t: t in ouvertes), \
         patch.object(am, "_creer_alerte",
                      side_effect=lambda bid, t, cat, msg, grav: creees.append((t, grav, msg))), \
         patch.object(am, "_resoudre_alertes",
                      side_effect=lambda bid, types: resolus.extend(types)):
        am.verifier_alertes("borne-test", "Bar de test", donnees)
    return creees, resolus


def _fin_papier(creees):
    return [c for c in creees if c[0] == "fin_papier"]


class TestRuptureTroisFeuilles(unittest.TestCase):
    def setUp(self):
        am._papier_rupture_ticks = 0
        am._dernier_code_non_interprete = None

    def test_trois_feuilles_rupture_apres_confirmation(self):
        c1, _ = _heartbeat(3)
        self.assertFalse(_fin_papier(c1), "une seule lecture ne suffit pas")
        c2, _ = _heartbeat(3)
        self.assertEqual([(t, g) for t, g, _ in _fin_papier(c2)], [("fin_papier", "critique")])
        self.assertIn("3 feuille", _fin_papier(c2)[0][2])

    def test_deux_et_une_feuille(self):
        _heartbeat(2)
        c, _ = _heartbeat(1)
        self.assertTrue(_fin_papier(c))

    def test_cinq_feuilles_rupture(self):
        _heartbeat(5)
        c, _ = _heartbeat(5)
        self.assertTrue(_fin_papier(c), "5 feuilles = seuil inclus")

    def test_six_feuilles_pas_de_rupture(self):
        _heartbeat(6)
        c, _ = _heartbeat(6)
        self.assertFalse(_fin_papier(c))

    def test_zero_ne_compte_pas(self):
        """0 peut etre une DS620 en veille : pas une preuve."""
        _heartbeat(0)
        c, _ = _heartbeat(0)
        self.assertFalse(_fin_papier(c))

    def test_lecture_parasite_isolee(self):
        _heartbeat(2)
        c, _ = _heartbeat(250)
        self.assertFalse(_fin_papier(c))
        c, _ = _heartbeat(2)
        self.assertFalse(_fin_papier(c), "le compteur de confirmation repart de zero")

    def test_statut_normal_ne_resout_pas_la_rupture(self):
        """A 3 feuilles l'imprimante est 'En veille' (code normal) : ce code
        ne doit pas lever l'alerte que le compteur vient de poser."""
        _, resolus = _heartbeat(3, ouvertes=("fin_papier",))
        self.assertNotIn("fin_papier", resolus)

    def test_veille_a_zero_ne_leve_pas_la_rupture(self):
        """Rupture a 3 feuilles -> plus personne n'imprime -> la DS620 s'endort
        et lit 0 avec un statut normal. Ce 0 ne doit PAS lever la rupture
        (sinon la borne rouvre avec 3 feuilles, puis rupture + SMS a chaque
        reveil)."""
        for statut in (EN_VEILLE, 0x18000):
            _, resolus = _heartbeat(0, status=statut, ouvertes=("fin_papier",))
            self.assertNotIn("fin_papier", resolus, hex(statut))

    def test_lecture_rejouee_ne_confirme_pas(self):
        """Un releve parasite rejoue par le heartbeat (DLL lente, port tenu
        par Kapsule) ne se confirme pas lui-meme."""
        _heartbeat(2)
        c, _ = _heartbeat(2, rejouee=True)
        self.assertFalse(_fin_papier(c))
        c, _ = _heartbeat(2)
        self.assertTrue(_fin_papier(c), "deux vrais releves = rupture")

    def test_compteur_inconnu_remet_a_zero(self):
        _heartbeat(2)
        _heartbeat(None)
        c, _ = _heartbeat(2)
        self.assertFalse(_fin_papier(c))

    def test_rouleau_change_leve_la_rupture(self):
        _, resolus = _heartbeat(400, ouvertes=("fin_papier",))
        self.assertIn("fin_papier", resolus)

    def test_fin_papier_dnp_toujours_active(self):
        """Le statut DNP 'Fin de papier' declenche toujours la rupture."""
        c, _ = _heartbeat(None, status=FIN_PAPIER)
        self.assertTrue(_fin_papier(c))

    def test_rx1_compteur_suffit(self):
        """RX1 : codes non interpretes, mais le compteur declenche la rupture."""
        _heartbeat(3, dll="CyStat64.dll")
        c, _ = _heartbeat(3, dll="CyStat64.dll")
        self.assertTrue(_fin_papier(c))

    def test_papier_bas_inchange(self):
        c, _ = _heartbeat(30)
        self.assertIn("papier_bas", [t for t, _, _ in c])
        self.assertFalse(_fin_papier(c))



class TestRuptureRX1BoutEnBout(unittest.TestCase):
    """RX1 du parc Ohlain (MB-50) : lecture REELLE par le collecteur
    (CyStat64, GetMediaCounter_R) puis decision d'alerte."""

    RX1 = [("DS-RX1", "USB003", "DS-RX1")]

    def setUp(self):
        am._papier_rupture_ticks = 0
        am._dernier_code_non_interprete = None

    def _lire(self, dll):
        from test_rx1_dll_selection import _run_collector
        return _run_collector(self.RX1, load_result=lambda name: dll, is_kapsule=True)

    def _verdict(self, lecture, ouvertes=()):
        creees, resolus = [], []
        donnees = dict(lecture, appareil_connecte=True, dslrbooth_running=True,
                       cash_interface_running=True, disque_libre_go=100.0, ssid_wifi="w")
        with patch.object(am, "verifier_kapsule_heartbeat"),              patch("monitoring.photo_app.is_kapsule_borne", return_value=True),              patch.object(am, "_est_dans_horaires", return_value=True),              patch.object(am, "_alerte_deja_ouverte", side_effect=lambda b, t: t in ouvertes),              patch.object(am, "_creer_alerte",
                          side_effect=lambda bid, t, cat, msg, grav: creees.append((t, grav))),              patch.object(am, "_resoudre_alertes",
                          side_effect=lambda bid, types: resolus.extend(types)):
            am.verifier_alertes("mb-50", "parc ohlain", donnees)
        return creees, resolus

    def test_rx1_trois_feuilles_rupture(self):
        from test_rx1_dll_selection import FakeDLL
        lecture = self._lire(FakeDLL("CyStat64.dll", counter=53, counter_r=3))
        self.assertEqual(lecture["feuilles_restantes"], 3)
        self.assertEqual(lecture["imprimante_dll"], "CyStat64.dll")
        self._verdict(lecture)
        creees, _ = self._verdict(lecture)
        self.assertIn(("fin_papier", "critique"), creees)

    def test_rx1_repli_sans_getmediacounter_r(self):
        """Repli sur GetMediaCounter : l'offset (50) est retire, la rupture
        part quand meme a 3 feuilles."""
        from test_rx1_dll_selection import FakeDLL
        dll = FakeDLL("CyStat64.dll", counter=53)
        del dll.GetMediaCounter_R
        lecture = self._lire(dll)
        self.assertEqual(lecture["feuilles_restantes"], 3)
        self._verdict(lecture)
        creees, _ = self._verdict(lecture)
        self.assertIn(("fin_papier", "critique"), creees)

    def test_rx1_repli_sans_offset_pas_de_faux_compteur(self):
        from test_rx1_dll_selection import FakeDLL
        dll = FakeDLL("CyStat64.dll", counter=53)
        del dll.GetMediaCounter_R
        del dll.GetMediaCountOffset
        self.assertIsNone(self._lire(dll)["feuilles_restantes"])

    def test_rx1_nouveau_rouleau_leve_la_rupture(self):
        from test_rx1_dll_selection import FakeDLL
        lecture = self._lire(FakeDLL("CyStat64.dll", counter=750, counter_r=700))
        _, resolus = self._verdict(lecture, ouvertes=("fin_papier",))
        self.assertIn("fin_papier", resolus)

    def test_rx1_endormie_a_zero_garde_la_rupture(self):
        from test_rx1_dll_selection import FakeDLL
        lecture = self._lire(FakeDLL("CyStat64.dll", counter=50, counter_r=0))
        _, resolus = self._verdict(lecture, ouvertes=("fin_papier",))
        self.assertNotIn("fin_papier", resolus)


if __name__ == "__main__":
    unittest.main(verbosity=2)
