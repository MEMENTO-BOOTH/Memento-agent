"""Tests du mutex partage agent <-> Kapsule sur le port DNP (v1.0.28.33).

"Kapsule" est simule par un VRAI process PowerShell qui prend le mutex
nomme, exactement comme le fera le script d'impression Kapsule.
"""

import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from monitoring import dnp_lock
from monitoring.dnp_lock import port_dnp_partage, PortOccupeParKapsule

# Nom de mutex propre aux tests : le vrai (Local\MementoKapsule_DNP_Port)
# peut etre tenu par un Kapsule qui tourne sur la machine de dev.
MUTEX_PORT_DNP = "Local\MementoKapsule_DNP_Port_TEST_" + str(os.getpid())
dnp_lock.MUTEX_PORT_DNP = MUTEX_PORT_DNP
dnp_lock._handle_mutex = None


def _kapsule_tient_le_mutex(secondes, relache=True):
    """Lance un PowerShell qui prend le mutex puis le garde `secondes`.
    relache=False : le process meurt sans ReleaseMutex (mutex abandonne)."""
    fin = "$m.ReleaseMutex()" if relache else "[Environment]::Exit(0)"
    script = (
        f"$m = New-Object System.Threading.Mutex($false, '{MUTEX_PORT_DNP}'); "
        f"$null = $m.WaitOne(10000); 'PRIS' | Out-Host; "
        f"Start-Sleep -Milliseconds {int(secondes * 1000)}; {fin}"
    )
    p = subprocess.Popen(
        ["powershell", "-NoProfile", "-Command", script],
        stdout=subprocess.PIPE, text=True,
    )
    # Attendre que PowerShell ait reellement pris le mutex.
    ligne = p.stdout.readline()
    p.stdout.close()
    assert "PRIS" in ligne, f"PowerShell n'a pas pris le mutex: {ligne!r}"
    return p


@unittest.skipUnless(sys.platform == "win32", "mutex Windows")
class TestMutexPartage(unittest.TestCase):
    def test_port_libre(self):
        with port_dnp_partage() as libre:
            self.assertTrue(libre)

    def test_kapsule_imprime_agent_saute(self):
        p = _kapsule_tient_le_mutex(3)
        try:
            t = time.monotonic()
            with port_dnp_partage() as libre:
                self.assertFalse(libre, "le port est tenu par Kapsule")
            self.assertLess(time.monotonic() - t, 1.5, "l'agent ne doit pas bloquer")
        finally:
            p.wait(10)
        with port_dnp_partage() as libre:
            self.assertTrue(libre, "Kapsule a relache : le port redevient libre")

    def test_kapsule_tue_mutex_abandonne(self):
        p = _kapsule_tient_le_mutex(0.2, relache=False)
        p.wait(10)
        with port_dnp_partage() as libre:
            self.assertTrue(libre, "mutex abandonne = acquis, jamais de blocage permanent")

    def test_agent_relache_kapsule_peut_prendre(self):
        """Apres une lecture agent, Kapsule doit obtenir le mutex tout de suite."""
        with port_dnp_partage() as libre:
            self.assertTrue(libre)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"$m = New-Object System.Threading.Mutex($false, '{MUTEX_PORT_DNP}'); "
             f"if ($m.WaitOne(500)) {{ 'OK'; $m.ReleaseMutex() }} else {{ 'BLOQUE' }}"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertIn("OK", r.stdout)

    def test_mutex_indisponible_laisse_passer(self):
        with mock.patch.object(dnp_lock, "_mutex", return_value=None):
            with port_dnp_partage() as libre:
                self.assertTrue(libre)


@unittest.skipUnless(sys.platform == "win32", "mutex Windows")
class TestEffetsCoteAgent(unittest.TestCase):
    def test_compteur_saute_la_lecture(self):
        from monitoring.printer_counter import _PrinterHandle
        h = _PrinterHandle()
        ouvert = []
        h.open = lambda: ouvert.append(1) or False
        p = _kapsule_tient_le_mutex(3)
        try:
            with mock.patch("monitoring.photo_app.is_kapsule_borne", return_value=False):
                self.assertEqual(h.read_counter_and_status(), (None, None))
        finally:
            p.wait(10)
        self.assertEqual(ouvert, [], "le port ne doit pas etre ouvert pendant l'impression Kapsule")

    def _heartbeat_pendant_impression(self, derniere):
        from monitoring.collectors import heartbeat

        def occupe():
            raise PortOccupeParKapsule()
        ancien = heartbeat._PRINTER_LAST_OK[0]
        heartbeat._PRINTER_LAST_OK[0] = derniere
        heartbeat._PRINTER_PENDING[0] = None
        try:
            with mock.patch.object(heartbeat, "lire_imprimante", occupe):
                return heartbeat._lire_imprimante_safe()
        finally:
            heartbeat._PRINTER_LAST_OK[0] = ancien
            heartbeat._PRINTER_PENDING[0] = None

    def test_heartbeat_rejoue_une_lecture_saine(self):
        derniere = {"imprimante_statut": "En veille", "imprimante_statut_code": 0x10001,
                    "feuilles_restantes": 422}
        res = self._heartbeat_pendant_impression(derniere)
        self.assertTrue(res.pop("_lecture_rejouee"), "marquee comme rejouee (v1.0.28.34)")
        self.assertEqual(res, derniere, "port occupe != imprimante deconnectee")
        self.assertIsNot(res, derniere, "le cache ne doit pas etre partage")

    def test_heartbeat_ne_rejoue_pas_une_erreur(self):
        """Une lecture 'deconnectee' unique ne doit pas compter deux fois
        (sinon alerte critique + SMS sans seconde preuve)."""
        derniere = {"imprimante_statut": "Imprimante déconnectée",
                    "imprimante_statut_code": None, "feuilles_restantes": 422,
                    "nom_imprimante": "DS-RX1"}
        res = self._heartbeat_pendant_impression(derniere)
        self.assertIsNone(res["imprimante_statut"])
        self.assertIsNone(res["imprimante_statut_code"])
        self.assertEqual(res["feuilles_restantes"], 422)
        self.assertEqual(derniere["imprimante_statut"], "Imprimante déconnectée", "cache intact")

    def test_heartbeat_sans_cache(self):
        res = self._heartbeat_pendant_impression(None)
        self.assertIsNone(res["imprimante_statut"])

    def test_collecteur_leve_port_occupe(self):
        """lire_imprimante ne doit PAS publier 'Imprimante deconnectee' ni
        'Erreur' quand Kapsule tient le port : il leve PortOccupeParKapsule."""
        from monitoring.collectors import printer as col
        faux = [("DP-DS620", "USB002", "Cx2Stat64.dll")]
        p = _kapsule_tient_le_mutex(3)
        try:
            with mock.patch("monitoring.photo_app.is_kapsule_borne", return_value=True), \
                 mock.patch.object(col, "ecarter_ports_ambigus", return_value=(faux, set())), \
                 mock.patch.object(col, "load_dll", side_effect=AssertionError("DLL touchee")):
                with self.assertRaises(PortOccupeParKapsule):
                    col.lire_imprimante()
        finally:
            p.wait(10)



class TestClassificationVeille(unittest.TestCase):
    """v1.0.28.33 : compteur a 0 = 'veille' SEULEMENT si l'imprimante se dit
    au repos. En fin de papier, c'est la derniere feuille qui vient de sortir."""

    def _lire(self, compteur, statut):
        from monitoring.printer_counter import _PrinterHandle

        class Dll:
            def GetStatus(self, h):
                return statut
        h = _PrinterHandle()
        h.dll, h.dll_name, h.h_port = Dll(), "Cx2Stat64.dll", 1
        h.open = lambda: True
        h.close = lambda: None
        with mock.patch("monitoring.photo_app.is_kapsule_borne", return_value=False),              mock.patch("monitoring.dnp_dll.read_media_counter", return_value=compteur):
            res = h.read_counter_and_status()
        return res, h.derniere_lecture

    def test_zero_au_repos_est_une_veille(self):
        self.assertEqual(self._lire(0, 0x10001), ((None, 0x10001), "veille"))

    def test_zero_en_fin_de_papier_n_est_pas_une_veille(self):
        self.assertEqual(self._lire(0, 0x10008)[1], "inconnu")

    def test_zero_en_impression_n_est_pas_une_veille(self):
        self.assertEqual(self._lire(0, 0x10002)[1], "inconnu")

    def test_lecture_normale(self):
        self.assertEqual(self._lire(250, 0x10001), ((250, 0x10001), "ok"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
