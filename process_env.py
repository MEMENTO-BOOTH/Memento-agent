"""Environnement propre pour les programmes lances par l'agent.

PyInstaller (mode onefile) passe au processus de l'agent des variables
internes : _PYI_ARCHIVE_FILE, _PYI_APPLICATION_HOME_DIR (le dossier
%TEMP%\\_MEIxxxxx de l'instance en cours), _PYI_PARENT_PROCESS_LEVEL...
Tout programme lance par l'agent en herite, et ses propres enfants aussi.

Bug v1.0.28.29 -> v1.0.28.32 (18/11/2026, MB-37 Barrilet + 6 autres bornes) :
l'agent lance l'installeur, qui relance le watchdog, qui relance
MementoAgent.exe. Ce nouvel agent voit _PYI_ARCHIVE_FILE egal a son propre
chemin : son bootloader se croit "enfant" de l'ancien agent et charge
python314.dll depuis l'ancien _MEI, que le watchdog vient de supprimer.
Resultat : "Failed to load Python DLL" a chaque relance, agent mort
jusqu'au redemarrage du PC.

Tout lancement d'un programme externe susceptible de relancer l'agent
(installeur de mise a jour) doit passer env=environnement_propre().
"""

import os

_VARIABLES_PYINSTALLER = ("_MEIPASS2",)
_PREFIXE_PYINSTALLER = "_PYI_"


def est_variable_pyinstaller(nom):
    nom = nom.upper()
    return nom.startswith(_PREFIXE_PYINSTALLER) or nom in _VARIABLES_PYINSTALLER


def environnement_propre(source=None):
    """Copie de l'environnement sans les variables internes de PyInstaller."""
    source = os.environ if source is None else source
    return {k: v for k, v in source.items() if not est_variable_pyinstaller(k)}
