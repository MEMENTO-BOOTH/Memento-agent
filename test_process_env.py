"""Tests du nettoyage d'environnement avant lancement de l'installeur.

Bug 18/11/2026 (MB-37 Barrilet + 6 bornes) : l'installeur lance par l'agent
heritait des variables PyInstaller, le nouvel agent ne demarrait plus
("Failed to load Python DLL ..._MEI55082\\python314.dll").
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from process_env import environnement_propre, est_variable_pyinstaller

ENV_AGENT = {
    "_PYI_ARCHIVE_FILE": r"C:\Users\x\AppData\Local\MementoAgent\MementoAgent.exe",
    "_PYI_APPLICATION_HOME_DIR": r"C:\Users\x\AppData\Local\Temp\_MEI55082",
    "_PYI_PARENT_PROCESS_LEVEL": "1",
    "_PYI_SPLASH_IPC": "0",
    "_MEIPASS2": r"C:\Users\x\AppData\Local\Temp\_MEI55082",
    "PATH": r"C:\Windows\system32",
    "SYSTEMROOT": r"C:\Windows",
    "TEMP": r"C:\Users\x\AppData\Local\Temp",
    "PYI_PAS_INTERNE": "garde",
}


class TestEnvironnementPropre(unittest.TestCase):
    def test_retire_toutes_les_variables_pyinstaller(self):
        env = environnement_propre(ENV_AGENT)
        for k in env:
            self.assertFalse(k.startswith("_PYI_"), k)
        self.assertNotIn("_MEIPASS2", env)

    def test_garde_le_reste(self):
        env = environnement_propre(ENV_AGENT)
        for k in ("PATH", "SYSTEMROOT", "TEMP", "PYI_PAS_INTERNE"):
            self.assertEqual(env[k], ENV_AGENT[k])

    def test_insensible_a_la_casse(self):
        self.assertTrue(est_variable_pyinstaller("_pyi_archive_file"))
        self.assertTrue(est_variable_pyinstaller("_meipass2"))
        self.assertFalse(est_variable_pyinstaller("PATH"))

    def test_ne_modifie_pas_la_source(self):
        src = dict(ENV_AGENT)
        environnement_propre(src)
        self.assertEqual(src, ENV_AGENT)

    def test_defaut_os_environ(self):
        with mock.patch.dict(os.environ, {"_PYI_ARCHIVE_FILE": "x", "KEEP_ME": "ok"}):
            env = environnement_propre()
        self.assertNotIn("_PYI_ARCHIVE_FILE", env)
        self.assertEqual(env["KEEP_ME"], "ok")


class TestLancementInstalleur(unittest.TestCase):
    """L'auto-update (engine.py) doit passer un env propre a Popen."""

    def test_auto_update_passe_env_propre(self):
        import monitoring.engine as engine

        with open(engine.__file__, encoding="utf-8") as f:
            src = f.read()
        debut = src.index('[tmp.name, "/VERYSILENT"')
        appel = src[debut - 200: debut + 300]
        self.assertIn("env=environnement_propre()", appel)

    def test_page_parametres_passe_env_propre(self):
        chemin = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings", "settings_widget.py")
        with open(chemin, encoding="utf-8") as f:
            src = f.read()
        debut = src.index('[path, "/VERYSILENT"')
        appel = src[debut - 200: debut + 200]
        self.assertIn("env=environnement_propre()", appel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
