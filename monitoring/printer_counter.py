"""PrinterCounterWatcher - verification physique de l'impression via le compteur DNP DS620.

Principe
--------
La DLL Cx2Stat64 expose GetMediaCounter qui donne le nombre de feuilles restantes
sur le rouleau. Ce compteur decroit de 1 a chaque impression physique reelle
(papier effectivement consomme, pas juste "job envoye").

On maintient un historique glissant du compteur (dernieres 10 minutes) et on
detecte pour chaque transaction Nayax si le papier est reellement sorti dans
une fenetre de 180 secondes apres paiement_at.

Cas traites
-----------
- Baisse detectee dans la fenetre : impression_verifiee_papier=true + impression_declenchee=true
- Aucune baisse apres 180 s      : anomalie_impression='non_delivree' + alerte critique
- DLL injoignable                : on ne touche pas la transaction (fallback keystroke P existant)
- Baisses multiples pour 1 tx    : anomalie_impression='multiple'
- Photo-booth sans TPE           : baisse ignoree (pas de pending)

Integration
-----------
Tick toutes les 3 s dans MonitoringEngine (comme EmentoWatcher / CashWatcher).
"""

import os
import sys
import ctypes
import platform
from datetime import datetime, timedelta, timezone
from collections import deque

import requests
import supabase_client as supa
from .dnp_lock import DNP_PORT_LOCK, port_dnp_partage


# --- Configuration ---------------------------------------------------
FENETRE_VERIFICATION_S = 180          # 3 min max entre paiement et sortie papier
HISTORIQUE_MAX_S = 600                # garder 10 min de compteur en RAM
# v1.0.28.33 : 5 -> 10 min. Une tx n'est accusee que sur un releve pris apres
# sa deadline (180 s) : il faut lui laisser le temps d'en obtenir un quand le
# compteur est illisible un moment (impressions Kapsule enchainees).
TX_LOOKBACK_S = 600                   # transactions a prendre en compte (10 min)

# Garde-fou contre les fausses baisses du compteur (cf. bug DNP veille=0).
# DS620 imprime en ~10s/photo et on poll toutes les 3s -> drop physique max
# par tick = 1 ou 2 photos. Au-dela, c'est un retour de veille / lecture
# DLL aberrante -> on ignore (pas d'event printer_events).
MAX_DROP_PER_TICK = 20
# v1.0.28.33 : statuts DNP qui signifient "au repos" (cf. STATUS_MAP).
STATUTS_VEILLE = {0x10001, 0x18000}
# Lectures "veille" consecutives exigees (20 x 3 s = 60 s, plus long qu'une
# impression) avant de tenir la derniere valeur connue pour une preuve.
VEILLE_LECTURES_MIN = 20
# v1.0.28.33 : lectures consecutives au meme niveau pour valider un saut du compteur
# (changement de rouleau). 2 lectures = 6 s a 3 s par tick.
SAUT_CONFIRMATIONS = 2


# --- Localisation DLL et imprimante -----------------------------------
# La recherche de chemin vit maintenant dans dnp_dll.py (partagee avec
# collectors/printer.py). _find_dll est garde comme alias de compat.
def _find_dll(dll_name="Cx2Stat64.dll"):
    from .dnp_dll import find_dll_path
    return find_dll_path(dll_name)


def _printer_dll_for(name, driver=None):
    """Retourne la DLL de statut a utiliser pour cette imprimante, ou None.

    IMPORTANT : ce watcher polle la DLL toutes les 3 s. On NE DOIT appeler
    PortInitialize qu'avec la DLL qui correspond au modele. Appeler Cx2Stat64
    sur une DS-RX1 provoque un segfault natif qui tue le process agent entier
    (observe v1.0.28.9 sur MB-50). Depuis v1.0.28.30 les RX1 ont leur propre
    DLL (CyStat64) et sont donc lisibles ; les modeles sans DLL connue
    (DS820, DS40, DS80, QW410) retournent None et ne sont jamais interroges.

    Sur borne Kapsule, ce chemin n'est atteint que pour les modeles que
    Kapsule ne sait pas lire (cf. KAPSULE_HEALTH_JSON_DLLS) : pour une DS620,
    read_counter_and_status() s'en tient a health.json."""
    from .alertes.constants import get_printer_dll
    return get_printer_dll(name, driver)


def _is_ds620(name):
    """Alias de compat. Vrai si une DLL de statut existe pour ce modele."""
    return _printer_dll_for(name) is not None


class _PrinterHandle:
    """Encapsule la DLL et le handle port. Recree si disconnect."""

    def __init__(self):
        self.dll = None
        self.dll_name = None   # DLL retenue : determine la fonction compteur
        self.h_port = -1
        self.name = None
        self.port = None
        # Log "DNP <modele> via <dll>" une seule fois, pas a chaque tick (3 s)
        self._dll_logged = False
        # Raison de la derniere lecture (cf. read_counter_and_status).
        self.derniere_lecture = "inconnu"
        # Heure de la mesure quand elle n'est pas "maintenant" (health.json).
        self.derniere_mesure_at = None

    def _candidats(self):
        """Liste triee des imprimantes DNP lisibles : [(nom, port, dll), ...].

        Separe de open() pour pouvoir connaitre le modele branche SANS ouvrir
        le port. Sur une borne Kapsule, le choix entre health.json et lecture
        directe depend du modele : il ne faut pas ouvrir un port pour
        decouvrir ensuite qu'on n'aurait pas du."""
        if platform.system() != "Windows":
            return []
        try:
            import winreg

            reg_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Print\Printers"
            candidats = []
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
                for i in range(100):
                    # EnumKey leve OSError = fin de l'enumeration -> break
                    # legitime. OSError plus loin (sur OpenKey/QueryValueEx
                    # pour une imprimante au registre atypique style
                    # "Microsoft Print to PDF") -> continue, sinon la DNP
                    # enumeree APRES n'est jamais trouvee (meme bug que fix
                    # Les Follies 06/11 cote collectors/printer.py).
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    try:
                        # v1.0.28.30 : on retient la DLL propre a chaque modele.
                        # Le driver du registre prime sur le nom affiche, qui
                        # est librement editable par l'operateur.
                        with winreg.OpenKey(
                            winreg.HKEY_LOCAL_MACHINE, f"{reg_path}\\{name}"
                        ) as pk:
                            port, _ = winreg.QueryValueEx(pk, "Port")
                            try:
                                driver, _ = winreg.QueryValueEx(pk, "Printer Driver")
                            except OSError:
                                driver = ""
                        dll_name = _printer_dll_for(name, driver)
                        if dll_name:
                            candidats.append((name, port, dll_name))
                    except OSError:
                        continue

            # Tri DETERMINISTE : prefere le nom le plus court (donc "DP-DS620"
            # avant "DP-DS620 (Copie 1)"), puis ordre alphabetique en secondaire.
            # winreg.EnumKey ne garantit pas d'ordre stable -> sans ce tri, quand
            # Windows a deux entrees pour la meme imprimante physique (copie
            # fantome apres reinstall driver, observe O divin Bethune 30/10),
            # cette boucle retenait tantot l'une tantot l'autre -> compteur
            # instable, impression_verifiee_papier aleatoire. Meme pattern que
            # le fix cote Kapsule Bar (src/main/printer/windows-driver.ts
            # resolveLivePrinter).
            # Cx2Stat64 (DS620) d'abord : cf. dll_probe_rank. La longueur du
            # nom est arbitraire vis-a-vis du modele, et sonder une RX1 avant
            # la DS620 reviendrait a essayer le chemin neuf avant le chemin
            # eprouve sur ~28 bornes.
            from .alertes.constants import dll_probe_rank, ecarter_ports_ambigus
            candidats.sort(key=lambda x: (dll_probe_rank(x[2]), len(x[0]), x[0]))
            # Meme port revendique par deux familles DNP = on ignore ce port.
            # Le registre decrit un pilote, pas le materiel reellement branche.
            candidats, _ecartes = ecarter_ports_ambigus(candidats)
            return candidats
        except Exception as e:
            print(f"[PRINTER_COUNTER] Erreur scan registre: {e}")
            return []

    def open(self):
        if platform.system() != "Windows":
            return False
        if self.h_port >= 0:
            return True
        candidats = self._candidats()
        if not candidats:
            return False
        try:
            from .dnp_dll import load_dll

            # PortInitialize serialise via DNP_PORT_LOCK pour ne pas entrer en
            # conflit avec le collector heartbeat. Sans ce lock, quand
            # printer_counter poll toutes les 3s et que le heartbeat tombe
            # pile au meme moment, l'un des deux echoue et l'agent conclut a
            # une 'Imprimante deconnectee' (fausse alerte).
            with DNP_PORT_LOCK:
                for name, port, dll_name in candidats:
                    dll = load_dll(dll_name)
                    if dll is None:
                        continue
                    try:
                        dll.PortInitialize.argtypes = [ctypes.c_wchar_p]
                        dll.PortInitialize.restype = ctypes.c_int
                        dll.GetStatus.argtypes = [ctypes.c_int]
                        dll.GetStatus.restype = ctypes.c_uint
                        dll.GetMediaCounter.argtypes = [ctypes.c_int]
                        dll.GetMediaCounter.restype = ctypes.c_int
                        h = dll.PortInitialize(port)
                    except Exception:
                        continue
                    if h >= 0 and dll.GetStatus(h) != 0x80000000:
                        self.dll = dll
                        self.dll_name = dll_name
                        self.name = name
                        self.port = port
                        self.h_port = h
                        if not self._dll_logged:
                            # alertes.log, pas stdout : c'est la seule trace
                            # exploitable a distance pour savoir quelle DLL
                            # l'agent a retenue sur une borne donnee.
                            msg = f"DNP {name} lue via {dll_name} (port {port})"
                            print(f"[PRINTER_COUNTER] {msg}")
                            try:
                                import activity_logger as alog
                                alog.log_generic("PRINTER_COUNTER", msg)
                            except Exception:
                                pass
                            self._dll_logged = True
                        return True
                    if h >= 0:
                        # PortRelease n'existe dans aucune des deux DLL
                        # (verifie 18/11/2026), on passe par call_optional
                        # pour que ce soit explicite plutot qu'avale.
                        from .dnp_dll import call_optional
                        call_optional(dll, "PortRelease", h)
            return False
        except Exception as e:
            print(f"[PRINTER_COUNTER] Erreur init DLL: {e}")
            return False

    def read_counter(self):
        """Retourne le compteur feuilles_restantes ou None si indisponible.
        Ouvre et ferme le port a chaque lecture pour ne pas bloquer l'impression."""
        c, _ = self.read_counter_and_status()
        return c

    def read_counter_and_status(self):
        """Retourne (compteur, status) ou (None, None) si indisponible.
        Une seule ouverture/fermeture du port pour les 2 valeurs.
        - status = bitfield brut DNP (cf STATUS_MAP de constants.py).
        - 0x80000000 = imprimante en erreur generale -> None.

        Bug DNP : quand l'imprimante est en veille / sommeil, GetMediaCounter
        renvoie 0 au lieu du vrai compteur. Si on le considere valide,
        on calcule un faux drop massif (ex: 353 -> 0 = 353 photos sorties).
        Resultat observe sur Latina Cafe le 14/06 : 3566 photos faussement
        comptees pour ~10 vraies sorties. -> on filtre counter <= 0 = None.

        Toute la sequence open+read+close tourne sous DNP_PORT_LOCK pour
        que le collector heartbeat ne tente pas de PortInitialize pendant
        qu'on tient le port (sinon il conclut a une deconnexion).

        Borne Kapsule : on privilegie la valeur que Kapsule publie dans son
        health.json, pour ne pas lui disputer le port qu'il tient pour
        imprimer. Pas de status DNP dans ce cas : seul le compteur nous
        interesse pour la detection 'photo non sortie'.
        v1.0.28.30 : exception pour les modeles que Kapsule ne sait pas lire.
        Il n'embarque que Cx2Stat64, donc une DS-RX1 n'apparaitra jamais dans
        son health.json ; l'agent la lit alors directement, puisque personne
        d'autre ne tient ce port.
        """
        from .photo_app import is_kapsule_borne
        if is_kapsule_borne():
            from . import kapsule_printer
            from .alertes.constants import KAPSULE_HEALTH_JSON_DLLS
            counter, mesure_at = kapsule_printer.read_media_counter_mesure()
            if counter is not None:
                self.derniere_lecture = "ok"
                self.derniere_mesure_at = mesure_at
                return counter, None
            # health.json muet. Deux causes possibles, et elles n'appellent
            # pas la meme reponse :
            #  - Kapsule sait lire ce modele mais n'a pas encore publie
            #    (demarrage, impression en cours) -> on attend, on ne va pas
            #    lui disputer le port.
            #  - Kapsule ne sait PAS lire ce modele. Il n'embarque que
            #    Cx2Stat64 : pour une DS-RX1 il ne publiera jamais rien, et
            #    attendre revient a rester aveugle indefiniment (MB-50, 13
            #    fausses alertes "photo non sortie" depuis le 15/11). Dans ce
            #    cas on lit le port nous-memes : Kapsule ne le tient pas,
            #    puisqu'il ne sait pas l'ouvrir.
            cands = self._candidats()
            if not cands or cands[0][2] in KAPSULE_HEALTH_JSON_DLLS:
                self.derniere_lecture = "inconnu"
                return None, None

        # v1.0.28.33 : + mutex partage avec Kapsule (cf. dnp_lock). Si
        # Kapsule tient le port (impression en cours), on saute la lecture :
        # (None, None) est deja le cas "compteur illisible", gere partout.
        # derniere_lecture (v1.0.28.33) dit POURQUOI le compteur manque :
        #   "occupe"  : Kapsule imprime et tient le port -> une photo peut
        #               etre en train de sortir, la derniere valeur connue ne
        #               prouve rien ;
        #   "veille"  : port ouvert, compteur a 0 = imprimante endormie, donc
        #               rien n'est en train d'imprimer -> la derniere valeur
        #               connue reste valable comme preuve (cf. phase 4).
        self.derniere_lecture = "inconnu"
        self.derniere_mesure_at = None   # None = mesure faite a l'instant
        with DNP_PORT_LOCK, port_dnp_partage() as port_libre:
            if not port_libre:
                self.derniere_lecture = "occupe"
                return None, None
            if not self.open():
                return None, None
            try:
                from .dnp_dll import read_media_counter
                # GetMediaCounter sur DS620, GetMediaCounter_R sur RX1 :
                # cf. MEDIA_COUNTER_FUNC. Sur une RX1, GetMediaCounter
                # renvoie 50 de trop (480 au lieu de 430, mesure MB-50).
                counter = read_media_counter(self.dll, self.dll_name, self.h_port)
                status = self.dll.GetStatus(self.h_port)
                self.close()
                if counter is not None and counter > 0:
                    self.derniere_lecture = "ok"
                elif counter is not None and status in STATUTS_VEILLE:
                    # Compteur a 0 ET l'imprimante se dit au repos. Un 0 en
                    # fin de rouleau (statut "Fin de papier") ou en erreur
                    # n'est PAS une veille : la derniere valeur connue (1)
                    # ferait alors accuser a tort la photo qui vient de
                    # sortir (trouve en relecture).
                    self.derniere_lecture = "veille"
                return (
                    counter if counter is not None and counter > 0 else None,
                    status if status != 0x80000000 else None,
                )
            except Exception:
                self.close()
                return None, None

    def close(self):
        with DNP_PORT_LOCK:
            if self.dll and self.h_port >= 0:
                # PortRelease n'existe dans aucune des deux DLL DNP (verifie
                # avec pefile le 18/11/2026). L'appel historique levait un
                # AttributeError avale par le try/except : le port n'a donc
                # jamais ete libere explicitement, et ca fonctionne ainsi
                # depuis des mois. call_optional rend ce non-appel explicite.
                from .dnp_dll import call_optional
                call_optional(self.dll, "PortRelease", self.h_port)
            self.h_port = -1


# --- Watcher principal -----------------------------------------------
class PrinterCounterWatcher:
    """Surveille le compteur DS620 et reconcilie avec les transactions Supabase.

    Flux (tick toutes les 3 s) :
      1. Lit compteur, ajoute a l'historique glissant
      2. Charge transactions des 5 dernieres minutes (impression_verifiee_papier=false)
      3. Pour chaque tx :
         - Si pas encore feuilles_avant : snapshot depuis historique au paiement_at
         - Si baisse detectee depuis paiement_at : PATCH verifiee=true + declenchee=true
         - Si deadline depassee : PATCH anomalie='non_delivree' + alerte
    """

    def __init__(self, borne_id, nom_lieu=None, on_print_started=None):
        self._borne_id = borne_id
        self._nom_lieu = nom_lieu or ""
        self._printer = _PrinterHandle()
        # Historique : deque de (datetime_utc, compteur)
        self._history = deque(maxlen=400)  # ~20 min a 3s
        # Memo des transactions deja resolues pour eviter logs en double
        self._resolved = set()
        # Transactions laissees en attente faute de compteur lisible. Sert
        # uniquement a ne journaliser le cas qu'une fois par transaction :
        # elles restent volontairement HORS de _resolved pour etre
        # reexaminees aux ticks suivants si le compteur redevient lisible.
        self._sans_preuve = set()
        # v1.0.28.33 : dernier niveau de feuille attribue a un paiement (une
        # feuille = un paiement, cf. phase 2). Reamorce au 1er tick depuis
        # Supabase, pour qu'un redemarrage de l'agent au milieu d'une rafale
        # ne redonne pas une feuille deja attribuee.
        self._niveau_attribue = None
        self._niveau_amorce = False
        self._demarrage_utc = datetime.now(timezone.utc)
        # Etat de la derniere lecture, pour la preuve en phase 4.
        self._derniere_lecture = None
        self._counter_now_at = None
        self._veille_n = 0
        self._trou = True
        self._saut_en_attente = None
        # Callback declenche quand le compteur baisse (impression physique detectee)
        self._on_print_started = on_print_started
        # printer_events : derniere valeur de statut connue (pour detecter les
        # transitions = un event seulement quand ca change, pas a chaque tick).
        self._last_status_code = None
        # Buffer des events qui ont rate leur POST (reseau coupe, Supabase
        # injoignable...). Reessaye au tick suivant. Cap a 100 pour eviter
        # une fuite memoire en cas d'incident reseau prolonge.
        self._failed_events = []
        # v1.0.28.26 : instrumentation activity_logger (ecrit dans alertes.log,
        # contrairement aux print() stdout qui sont perdus en mode Hidden).
        # Pour diagnostiquer le bug 25/09 : phase 1 ne snapshot plus
        # feuilles_avant sur les 5 bornes dslrBooth (Le confess, O divin,
        # American bar, Box bar, La Planque).
        self._tick_count = 0
        self._boot_logged = False
        # Log summary toutes les 20 ticks = 60 s (l'agent tick toutes les 3 s).
        # Evite de spammer alertes.log tout en donnant un pouls du watcher.
        self._tick_log_interval = 20

    def set_on_print_started(self, cb):
        self._on_print_started = cb

    # --- Lecture compteur & historique -------------------------------
    def _tick_counter(self):
        counter, status = self._printer.read_counter_and_status()
        # Historique en UTC tz-aware : paiement_at est UTC en base, donc le
        # lookup _counter_at(paiement_at) doit comparer des datetimes dans
        # le meme referentiel sinon decalage de 2h (= CEST). Cf. Bug 4.
        now = datetime.now(timezone.utc)

        self._derniere_lecture = getattr(self._printer, "derniere_lecture", None)

        # v1.0.28.33 : SAUT = le compteur remonte (quelle que soit la hauteur)
        # ou baisse de plus de MAX_DROP_PER_TICK d'un coup. Un saut isole est
        # une lecture parasite : on l'ignore et on rend la derniere valeur
        # sure. Confirme par SAUT_CONFIRMATIONS lectures consecutives au meme
        # niveau (+/- 2), c'est un CHANGEMENT DE ROULEAU (neuf, entame remis,
        # ou plus bas) ou une reprise apres un long trou : tout ce qui precede
        # ne vaut plus, historique et niveau attribue repartent a zero.
        #
        # Avant : seule une remontee de plus de 100 etait vue comme un
        # rouleau neuf (un rouleau entame remis a +50 laissait l'ancien
        # niveau en place -> fausses alertes en serie), et une vraie baisse de
        # plus de 20 gelait l'historique jusqu'au redemarrage de l'agent.
        # Heure de la mesure : celle de Kapsule pour une valeur health.json.
        mesure_at = getattr(self._printer, "derniere_mesure_at", None) or now
        if counter is not None and self._history:
            dernier = self._history[-1][1]
            if counter > dernier or dernier - counter > MAX_DROP_PER_TICK:
                attente = getattr(self, "_saut_en_attente", None)
                # (valeur courante, nb de MESURES, 1re valeur, heure 1re
                # mesure, heure derniere mesure). Une meme mesure health.json
                # relue a chaque tick ne compte qu'une fois.
                if attente and abs(attente[0] - counter) <= 2:
                    n = attente[1] + (1 if mesure_at != attente[4] else 0)
                    attente = (counter, n, attente[2], attente[3], mesure_at)
                else:
                    attente = (counter, 1, counter, mesure_at, mesure_at)
                self._saut_en_attente = attente
                if attente[1] < SAUT_CONFIRMATIONS:
                    # Lecture non fiable : traitee comme "pas de lecture" (et
                    # surtout pas comme un releve frais de l'ancienne valeur,
                    # que la phase 4 prendrait pour une preuve).
                    print(f"[PRINTER_COUNTER] saut non confirme {dernier}->{counter}, ignore")
                    self._derniere_lecture = "saut"
                    self._noter_lecture(None, now)
                    return None
                self._saut_en_attente = None
                self._history.clear()
                self._niveau_attribue = None
                # Les paiements faits AVANT ce saut ont ete releves sur
                # l'ancien rouleau / l'ancienne serie de valeurs : la phase 2
                # les repart de la 1re valeur d'apres le saut, en tardifs.
                self._saut_id = getattr(self, "_saut_id", 0) + 1
                self._saut_valeur = attente[2]
                # Coupure = heure de CONFIRMATION par l'agent, pas heure de la
                # 1re mesure post-saut : sur Kapsule, un paiement peut tomber
                # entre la mesure et la lecture du fichier, et etre releve sur
                # l'ancien rouleau (trouve en relecture, fausse alerte).
                self._saut_at = now
                # On repart de la 1re valeur lue apres le saut (une feuille a
                # pu sortir entre les deux lectures de confirmation).
                self._history.append((attente[3], attente[2]))
                try:
                    import activity_logger as alog
                    alog.log_generic(
                        "PRINTER_COUNTER",
                        f"changement de rouleau ou reprise : {dernier} -> {counter}, historique remis a zero",
                    )
                except Exception:
                    pass
            else:
                self._saut_en_attente = None

        # Detecter baisse compteur = photo physiquement sortie
        drop = 0
        if counter is not None and self._history and counter < self._history[-1][1]:
            drop = self._history[-1][1] - counter
            if self._on_print_started:
                try:
                    self._on_print_started()
                except Exception as e:
                    print(f"[PRINTER_COUNTER] on_print_started error: {e}")

        self._noter_lecture(counter, mesure_at)
        if counter is not None and (not self._history or mesure_at > self._history[-1][0]):
            # Une meme mesure health.json relue a chaque tick n'est ajoutee
            # qu'une fois, a l'heure ou Kapsule l'a faite.
            self._history.append((mesure_at, counter))
            # Nettoyage > HISTORIQUE_MAX_S
            cutoff = now - timedelta(seconds=HISTORIQUE_MAX_S)
            # v1.0.28.33 : on garde la DERNIERE entree plus vieille que le
            # cutoff. Apres une longue periode sans lecture (veille RX1,
            # impression Kapsule qui tient le port), c'est la valeur d'avant
            # le trou : sans elle, _counter_at() ne trouve rien pour un
            # paiement fait pendant le trou et feuilles_avant est pris sur
            # counter_now, potentiellement APRES la sortie de sa propre
            # feuille -> fausse alerte "photo non sortie".
            while len(self._history) > 1 and self._history[1][0] < cutoff:
                self._history.popleft()

        # printer_events : log d'evenement event-based pour la table d'historique
        # imprimante. Une ligne soit a chaque baisse de compteur (= photo
        # physique sortie), soit a chaque changement de statut. Permet au
        # dashboard d'afficher l'etat exact au moment de chaque photo (pas
        # juste 'Impression') et de tracer les sorties non payees (tests).
        status_changed = (status is not None and status != self._last_status_code)
        if drop > 0 or status_changed:
            self._log_printer_event(now, counter, drop, status)
        if status is not None:
            self._last_status_code = status

        # Retry des events qui ont rate (au cas ou Supabase etait injoignable)
        if self._failed_events:
            self._flush_failed_events()

        return counter

    # --- printer_events : historique imprimante event-based ----------
    def _statut_clair(self, status_code):
        """Decode le bitfield DNP en texte humain via STATUS_MAP."""
        from .alertes.constants import STATUS_MAP
        if status_code is None:
            return "Inconnu"
        return STATUS_MAP.get(status_code, f"Code non mappe (0x{status_code:08X})")

    def _log_printer_event(self, ts_utc, counter, drop, status_code):
        """Construit le payload et tente le POST. En cas d'echec, bufferise."""
        if not self._borne_id:
            return
        payload = {
            "borne_id": self._borne_id,
            "timestamp": ts_utc.isoformat(),
            "feuilles_restantes": counter,
            "photos_sorties": drop,
            "imprimante_statut": self._statut_clair(status_code),
        }
        if not self._post_event(payload):
            self._failed_events.append(payload)
            # Cap : on garde les 100 plus recents en cas de panne reseau longue
            if len(self._failed_events) > 100:
                self._failed_events = self._failed_events[-100:]

    def _post_event(self, payload):
        """POST silencieux sur printer_events. Retourne True si succes."""
        try:
            r = supa.http_post(
                f"{supa.SUPABASE_URL}/rest/v1/printer_events",
                headers=supa.HEADERS_MINIMAL,
                json=payload,
                timeout=3,
            )
            return r.status_code in (200, 201, 204)
        except Exception:
            return False

    def _flush_failed_events(self):
        """Retry les events bufferises. Garde ceux qui echouent encore."""
        still_failing = []
        for ev in self._failed_events:
            if not self._post_event(ev):
                still_failing.append(ev)
        self._failed_events = still_failing

    def tick_counter_only(self):
        """Poll rapide du compteur uniquement (pour overlay reactif).
        N'effectue aucun appel Supabase, ne fait que detecter la baisse."""
        self._tick_counter()

    def _counter_at(self, ts_utc):
        """Retourne le compteur connu au plus proche (avant ou egal) de ts_utc.
        None si historique ne remonte pas assez loin."""
        best = None
        for t, v in self._history:
            if t <= ts_utc:
                best = v
            else:
                break
        return best

    # --- Supabase ----------------------------------------------------
    def _fetch_pending_transactions(self):
        cutoff = (
            datetime.now().astimezone() - timedelta(seconds=TX_LOOKBACK_S)
        ).isoformat().replace("+", "%2B")
        try:
            r = supa.http_get(
                f"{supa.SUPABASE_URL}/rest/v1/transactions"
                f"?borne_id=eq.{self._borne_id}"
                f"&impression_verifiee_papier=eq.false"
                f"&anomalie_impression=is.null"
                f"&paiement_at=gte.{cutoff}"
                f"&montant=gt.0"
                f"&order=paiement_at.asc"
                f"&select=id,paiement_at,feuilles_avant,carte_4_derniers",
                headers=supa.HEADERS, timeout=5,
            )
            if r.status_code == 200:
                return r.json() or []
            # v1.0.28.26 : logger explicitement les status != 200 dans
            # alertes.log pour tracer le bug 25/09. Avant seuls les prints
            # stdout (perdus en mode Hidden) etaient emis -> on ne savait
            # pas si le fetch echouait silencieusement.
            try:
                import activity_logger as alog
                body = (r.text or "")[:200].replace("\n", " ")
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"fetch tx FAIL status={r.status_code} body={body}",
                )
            except Exception:
                pass
        except Exception as e:
            print(f"[PRINTER_COUNTER] Erreur fetch tx: {e}")
            try:
                import activity_logger as alog
                alog.log_generic("PRINTER_COUNTER", f"fetch tx EXCEPTION {type(e).__name__}: {e}")
            except Exception:
                pass
        return []

    def _avant_tardif_set(self):
        """Ids des tx dont feuilles_avant vient de counter_now (cf. phase 1).
        Cree a la demande : les objets de test construits par __new__ n'ont
        pas cet attribut."""
        s = getattr(self, "_avant_tardif", None)
        if s is None:
            s = self._avant_tardif = set()
        return s

    def _noter_lecture(self, counter, mesure_at):
        """Tient a jour, pour la phase 4 :
          - _counter_now_at : heure de mesure de la valeur rendue ce tick ;
          - _veille_n       : lectures 'veille' consecutives ;
          - _trou           : au moins un tick sans lecture exploitable
                              (port occupe, saut, inconnu) depuis la
                              derniere vraie valeur."""
        if counter is not None:
            self._counter_now_at = mesure_at
            self._veille_n = 0
            self._trou = False
            return
        self._counter_now_at = None
        if getattr(self, "_derniere_lecture", None) == "veille":
            self._veille_n = getattr(self, "_veille_n", 0) + 1
        else:
            self._veille_n = 0
            self._trou = True

    def _est_tardif(self, tx, paiement_at):
        """True si le feuilles_avant de cette tx n'est pas une preuve fiable :
        pris sur counter_now (cf. phase 1), ou tx payee avant le demarrage de
        ce process (le process precedent a pu le relever trop tard, et cette
        information s'est perdue au redemarrage)."""
        if tx["id"] in self._avant_tardif_set():
            return True
        # Paye avant un changement de rouleau confirme : releve sur l'ancien.
        saut_at = getattr(self, "_saut_at", None)
        if saut_at is not None and paiement_at < saut_at:
            return True
        demarrage = getattr(self, "_demarrage_utc", None)
        return demarrage is not None and paiement_at < demarrage

    def _amorcer_niveau_attribue(self):
        """Une fois par vie du process : reprend le niveau de la derniere
        feuille attribuee dans la fenetre TX_LOOKBACK_S. Sans ca, un agent
        relance juste apres avoir valide le 2e paiement d'une rafale
        pourrait redonner la meme feuille au 3e (cf. phase 2). Un echec ne
        fait que revenir au comportement sans amorce."""
        self._niveau_amorce = True
        cutoff = (
            datetime.now().astimezone() - timedelta(seconds=TX_LOOKBACK_S)
        ).isoformat().replace("+", "%2B")
        try:
            r = supa.http_get(
                f"{supa.SUPABASE_URL}/rest/v1/transactions"
                f"?borne_id=eq.{self._borne_id}"
                f"&impression_verifiee_papier=eq.true"
                f"&feuilles_apres=not.is.null"
                f"&paiement_at=gte.{cutoff}"
                f"&order=paiement_at.desc&limit=1"
                f"&select=feuilles_apres",
                headers=supa.HEADERS, timeout=5,
            )
            if r.status_code == 200:
                rows = r.json() or []
                if rows and isinstance(rows[0].get("feuilles_apres"), int):
                    self._niveau_attribue = rows[0]["feuilles_apres"]
        except Exception:
            pass

    def _patch(self, tx_id, data):
        try:
            r = supa.http_patch(
                f"{supa.SUPABASE_URL}/rest/v1/transactions?id=eq.{tx_id}",
                headers=supa.HEADERS_MINIMAL,
                json=data,
                timeout=5,
            )
            # v1.0.28.26 : check status_code (avant on retournait True meme
            # sur 4xx/5xx silencieux). Log l'echec dans alertes.log.
            if r.status_code in (200, 201, 204):
                return True
            try:
                import activity_logger as alog
                body = (r.text or "")[:200].replace("\n", " ")
                keys = ",".join(data.keys())
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"PATCH FAIL tx={tx_id[:8]} status={r.status_code} "
                    f"fields={keys} body={body}",
                )
            except Exception:
                pass
            return False
        except Exception as e:
            print(f"[PRINTER_COUNTER] Erreur PATCH {tx_id[:8]}: {e}")
            try:
                import activity_logger as alog
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"PATCH EXCEPTION tx={tx_id[:8]} {type(e).__name__}: {e}",
                )
            except Exception:
                pass
            return False

    def _creer_alerte_non_delivree(self, tx_id, carte_4_derniers=None, paiement_at=None):
        bar = self._nom_lieu or "la borne"
        suffixe_carte = f" (**{carte_4_derniers})" if carte_4_derniers else ""
        if paiement_at is not None:
            local = paiement_at.astimezone() if paiement_at.tzinfo else paiement_at
            heure = local.strftime("%H:%M")
        else:
            heure = datetime.now().strftime("%H:%M")
        message = f"Un client{suffixe_carte} a paye sur {bar} a {heure} mais sa photo n'est pas sortie de l'imprimante."
        payload = {
            "borne_id": self._borne_id,
            "type": "impression_non_delivree",
            "source": "printer_counter",
            "message": message,
            "gravite": "critique",
            "statut": "ouverte",
            "timestamp": datetime.now().astimezone().isoformat(),
        }
        # POST via session HTTP globale (pool auto-reset si N timeouts, cf.
        # fix Parc Ohlain v1.0.28.22). On check le status_code et on log la
        # raison exacte si Supabase rejette (avant v1.0.28.22 : aucun check,
        # le POST echouait en silence depuis des mois sur ce type d'alerte,
        # 0 ligne 'impression_non_delivree' jamais inseree en base).
        ok = False
        try:
            r = supa.http_post(
                f"{supa.SUPABASE_URL}/rest/v1/alertes",
                headers=supa.HEADERS_MINIMAL,
                json=payload,
                timeout=10,
            )
            if r.status_code in (200, 201, 204):
                ok = True
            elif r.status_code == 400 and "PGRST204" in (r.text or ""):
                # Meme garde-fou que heartbeat v1.0.28.18 : colonne manquante
                # cote base. On retire la colonne fautive et on retry.
                import re
                m = re.search(r"Could not find the '([^']+)' column", r.text or "")
                if m and m.group(1) in payload:
                    missing = m.group(1)
                    print(f"[PRINTER_COUNTER] colonne absente '{missing}' -> retry sans")
                    payload.pop(missing, None)
                    r2 = supa.http_post(
                        f"{supa.SUPABASE_URL}/rest/v1/alertes",
                        headers=supa.HEADERS_MINIMAL,
                        json=payload,
                        timeout=10,
                    )
                    ok = r2.status_code in (200, 201, 204)
                    if not ok:
                        print(f"[ALERTE INSERT ECHEC] retry status={r2.status_code} body={(r2.text or '')[:400]}")
            if not ok and r.status_code not in (400,):
                # Retry 1x sur 5xx / 502 / 503 (hiccup Kong / PostgREST)
                if 500 <= r.status_code < 600:
                    import time as _t; _t.sleep(1)
                    r3 = supa.http_post(
                        f"{supa.SUPABASE_URL}/rest/v1/alertes",
                        headers=supa.HEADERS_MINIMAL,
                        json=payload,
                        timeout=10,
                    )
                    ok = r3.status_code in (200, 201, 204)
                    if not ok:
                        print(f"[ALERTE INSERT ECHEC] retry 5xx status={r3.status_code} body={(r3.text or '')[:400]}")
            if not ok:
                print(f"[ALERTE INSERT ECHEC] status={r.status_code} body={(r.text or '')[:400]} payload_type={payload.get('type')}")
        except Exception as e:
            print(f"[PRINTER_COUNTER] Exception POST alerte: {e}")

        # UI locale et activity log TOUJOURS, meme si l'INSERT a rate —
        # l'operateur voit au moins l'alerte sur l'ecran de la borne.
        try:
            import activity_logger as alog
            alog.ui_alerte(
                message,
                "icon_impression_non_delivree.svg",
                resolved=False,
            )
        except Exception:
            pass
        status_label = "cree" if ok else "ECHEC (voir log)"
        print(f"[PRINTER_COUNTER] Alerte {status_label} pour tx {tx_id[:8]}")

    # --- Tick principal ----------------------------------------------
    def tick(self):
        """Appele toutes les 3 s par MonitoringEngine.

        Algo en 3 phases pour eviter plusieurs bugs historiques :

          Phase 1 — Snapshot feuilles_avant manquant pour chaque pending.
                    On le fait separement de la marquage pour pouvoir
                    pre-calculer combien de tx vont etre marquees.

          Phase 2 — Decider combien de tx marquer comme imprimees (oldest
                    first). On itere et incremente un compteur de feuilles
                    deja attribuees aux plus anciennes : ca empeche le bug
                    'ne s'empile plus' (toutes les pending marquees d'un coup
                    a la 1ere baisse) tout en respectant l'ordre FIFO.

          Phase 3 — Marquer : la feuille la plus haute pour la tx la plus
                    ancienne (Bug 2 fixe — avant, l'ordre etait inverse).

        Bugs traites au passage :
          - Bug 1 : feuilles_apres = None quand DLL injoignable au tick
                    deadline -> fallback sur la derniere valeur connue de
                    l'historique, sinon on omet la cle.
          - Bug 4 : paiement_at est UTC, datetime.now() etait local Paris
                    -> ecart gonfle de 2h -> deadline 180s tirait toujours.
                    Tout est desormais tz-aware en UTC.
        """
        # v1.0.28.26 : log du boot une seule fois pour savoir que le watcher
        # tourne bien sur cette borne (sinon on ne sait rien car les print()
        # stdout sont perdus en mode Start-Process Hidden).
        if not self._boot_logged:
            try:
                import activity_logger as alog
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"watcher demarre borne_id={self._borne_id[:8]} nom={self._nom_lieu}",
                )
            except Exception:
                pass
            self._boot_logged = True

        self._tick_count += 1
        counter_now = self._tick_counter()

        pending = self._fetch_pending_transactions()

        # v1.0.28.26 : heartbeat watcher toutes les 20 ticks (= 60 s). Permet
        # de verifier a distance que le watcher tick, quelle est la valeur du
        # compteur, combien de tx sont visibles. Cle pour diagnostiquer le
        # bug 25/09 ou phase 1 ne snapshot plus feuilles_avant.
        if self._tick_count % self._tick_log_interval == 0:
            try:
                import activity_logger as alog
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"tick #{self._tick_count} counter_now={counter_now} "
                    f"pending={len(pending)} history={len(self._history)} "
                    f"resolved_cache={len(self._resolved)}",
                )
            except Exception:
                pass

        if not pending:
            return

        now_utc = datetime.now(timezone.utc)

        # Parser paiement_at en tz-aware (Bug 4 : avant on strippait la tz et
        # on comparait a un local naive -> 2h de decalage en CEST).
        parsed = []
        for tx in pending:
            if tx["id"] in self._resolved:
                continue
            paiement_at_str = tx.get("paiement_at") or ""
            try:
                clean = paiement_at_str.replace("Z", "+00:00")
                paiement_at = datetime.fromisoformat(clean)
                if paiement_at.tzinfo is None:
                    # Format inattendu sans tz : on assume UTC (paiement_at
                    # est stocke en UTC en base Supabase).
                    paiement_at = paiement_at.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            parsed.append((tx, paiement_at))

        if not parsed:
            return

        # --- Phase 1 : snapshot feuilles_avant manquant ---
        if counter_now is not None:
            for tx, paiement_at in parsed:
                if tx.get("feuilles_avant") is None:
                    ref = self._counter_at(paiement_at)
                    source = "history" if ref is not None else "counter_now"
                    if ref is None:
                        ref = counter_now
                        # Releve possiblement pris APRES la sortie de la
                        # feuille de cette tx : exemptee de la regle "une
                        # feuille = un paiement" (cf. phase 2).
                        self._avant_tardif_set().add(tx["id"])
                    ok = self._patch(tx["id"], {"feuilles_avant": ref})
                    tx["feuilles_avant"] = ref
                    # v1.0.28.26 : logger chaque snapshot pour tracer le bug 25/09
                    try:
                        import activity_logger as alog
                        alog.log_generic(
                            "PRINTER_COUNTER",
                            f"phase1 snapshot tx={tx['id'][:8]} "
                            f"feuilles_avant={ref} (source={source}) patch_ok={ok}",
                        )
                    except Exception:
                        pass
        elif any(tx.get("feuilles_avant") is None for tx, _ in parsed):
            # v1.0.28.33 : seulement s'il reste vraiment un releve a faire
            # (sinon une ligne par tick pendant toute une veille).
            # v1.0.28.26 : phase 1 skip car counter_now=None (imprimante en
            # veille). Logger pour quantifier combien de fois on rate le
            # snapshot a cause du bug veille DS620.
            try:
                import activity_logger as alog
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"phase1 SKIP counter_now=None pending={len(parsed)} "
                    f"(imprimante en veille, feuilles_avant pas snapshote)",
                )
            except Exception:
                pass

        # --- Phase 2 : quelles tx marquer (oldest first) ---
        # v1.0.28.33 : UNE FEUILLE = UN PAIEMENT, y compris d'un tick a
        # l'autre. Chaque tx marquee consomme le niveau de feuille juste sous
        # son point de depart, et _niveau_attribue retient le dernier niveau
        # consomme : la tx suivante part au plus de ce niveau-la.
        #
        # Bug corrige (MB-50, 22/11/2026, carte ••2406) : 3 paiements, 2
        # feuilles. Les paiements 2 et 3 avaient tous deux feuilles_avant=427
        # (le 3e paye avant que la feuille du 2e sorte). La feuille 427->426
        # a valide le 2e a un tick, puis le 3e au tick suivant : l'ancienne
        # protection (compteur effectif) ne valait qu'a l'interieur d'un tick.
        # Resultat : un paiement sans photo valide, aucune alerte.
        #
        # Attribution FIFO : si une photo manque, c'est la tx la plus recente
        # qui est signalee. Le NOMBRE de photos manquantes est exact ; leur
        # attribution a un paiement precis dans une rafale ne l'est pas
        # forcement (rien ne relie une feuille a un paiement).
        #
        # Exception : une tx dont feuilles_avant a ete pris sur counter_now
        # (pas d'historique au moment du paiement : redemarrage, veille) peut
        # avoir ete relevee APRES la sortie de sa propre feuille. Lui imposer
        # le niveau, ou lui laisser consommer un niveau, ferait accuser a tort
        # le paiement suivant (cas trouve en relecture). Elle est donc
        # validee sur sa baisse propre, sans toucher au niveau, sans bloquer
        # les suivantes, et n'est JAMAIS accusee en phase 4. Au pire une
        # alerte manquee, jamais une fausse. Memes regles pour une tx payee
        # avant le demarrage de ce process (son feuilles_avant a pu etre pris
        # tardivement par le process precedent) et pour une tx relevee sur
        # l'ancien rouleau.
        to_mark = []
        if counter_now is not None:
            if not getattr(self, "_niveau_amorce", True):
                self._amorcer_niveau_attribue()
            niveau = getattr(self, "_niveau_attribue", None)
            # Le compteur au-dessus du niveau = rouleau change (une remontee
            # parasite isolee n'arrive pas jusqu'ici : _tick_counter ne la
            # rend qu'une fois confirmee). Les niveaux consommes ne valent plus.
            if niveau is not None and counter_now > niveau:
                niveau = None
                self._niveau_attribue = None
            for tx, paiement_at in parsed:
                feuilles_avant = tx.get("feuilles_avant")
                if feuilles_avant is None:
                    break
                saut_at = getattr(self, "_saut_at", None)
                rebases = getattr(self, "_rebases", None)
                if rebases is None:
                    rebases = self._rebases = {}
                deja = rebases.get(tx["id"])
                if deja is not None and deja[0] == getattr(self, "_saut_id", None):
                    # Reappliquee a chaque tick : si le PATCH a echoue, le
                    # fetch ramene l'ancienne valeur.
                    feuilles_avant = deja[1]
                    tx["feuilles_avant"] = feuilles_avant
                elif saut_at is not None and paiement_at < saut_at:
                    # Paye avant un saut confirme (changement de rouleau, dans
                    # un sens ou dans l'autre) : son releve ne vaut plus. On
                    # repart de la 1re valeur d'apres le saut, en tardif :
                    # jamais accusee, et elle ne consomme aucun niveau.
                    feuilles_avant = self._saut_valeur
                    tx["feuilles_avant"] = feuilles_avant
                    self._patch(tx["id"], {"feuilles_avant": feuilles_avant})
                    self._avant_tardif_set().add(tx["id"])
                    rebases[tx["id"]] = (self._saut_id, feuilles_avant)
                tardif = self._est_tardif(tx, paiement_at)
                if niveau is None or tardif:
                    depart = feuilles_avant
                else:
                    depart = min(feuilles_avant, niveau)
                feuilles_apres = depart - 1
                if counter_now <= feuilles_apres:
                    to_mark.append((tx, paiement_at, feuilles_apres))
                    if not tardif:
                        niveau = feuilles_apres
                elif tardif:
                    # Ne consomme aucun niveau : ne bloque pas les suivantes.
                    continue
                else:
                    # FIFO : les suivantes partent d'un niveau <= a celui-ci.
                    break
            if to_mark:
                self._niveau_attribue = niveau

        # --- Phase 3 : marquer to_mark ---
        # Plus ancienne = plus haute valeur (juste apres la 1ere impression).
        marked_ids = set()
        for tx, _, feuilles_apres in to_mark:
            self._patch(tx["id"], {
                "feuilles_apres": feuilles_apres,
                "impression_verifiee_papier": True,
                "impression_declenchee": True,
                "anomalie_impression": None,
            })
            self._resolved.add(tx["id"])
            marked_ids.add(tx["id"])
            try:
                import activity_logger as alog
                alog.log_tpe_confirmation(tx["id"])
            except Exception:
                pass
            print(
                f"[PRINTER_COUNTER] Impression verifiee {tx['id'][:8]} "
                f"({tx.get('feuilles_avant')}->{feuilles_apres})"
            )
            # v1.0.28.26 : trace phase 3 dans alertes.log (pas juste stdout)
            try:
                alog.log_generic(
                    "PRINTER_COUNTER",
                    f"phase3 verif=true tx={tx['id'][:8]} "
                    f"{tx.get('feuilles_avant')}->{feuilles_apres}",
                )
            except Exception:
                pass

        # --- Phase 4 : deadline pour les non marquees ---
        for tx, paiement_at in parsed:
            tx_id = tx["id"]
            if tx_id in marked_ids or tx_id in self._resolved:
                continue
            ecart = (now_utc - paiement_at).total_seconds()
            if ecart > FENETRE_VERIFICATION_S:
                # Bug 1 : ne pas ecrire null si DLL injoignable. On retombe
                # sur la derniere valeur connue de l'historique. Si on a
                # vraiment rien (process qui vient de demarrer), on omet la
                # cle plutot que d'ecrire null.
                # v1.0.28.33 : la preuve doit etre un releve pris APRES la
                # deadline. Une valeur d'historique anterieure (imprimante
                # illisible a ce tick, typiquement parce que Kapsule tient le
                # port pendant qu'il imprime CETTE photo) ne prouve rien : la
                # feuille peut sortir la seconde d'apres.
                deadline = paiement_at + timedelta(seconds=FENETRE_VERIFICATION_S)
                # counter_now ne vaut preuve que s'il a ete MESURE apres la
                # deadline (une valeur health.json peut dater d'avant).
                mesure_at = getattr(self, "_counter_now_at", None)
                last_known = None
                if counter_now is not None and (mesure_at is None or mesure_at >= deadline):
                    last_known = counter_now
                # Exception : imprimante endormie (port ouvert, compteur a 0,
                # statut "au repos") depuis au moins 60 s, SANS trou de lecture depuis la
                # derniere vraie valeur. Elle n'imprime pas : cette valeur
                # reste valable (photo jamais envoyee sur une RX1 rendormie).
                endormie = (
                    getattr(self, "_derniere_lecture", None) == "veille"
                    and getattr(self, "_veille_n", 0) >= VEILLE_LECTURES_MIN
                    and not getattr(self, "_trou", True)
                    # Derniere valeur trop basse pour couvrir les paiements
                    # en attente = fin de rouleau probable, pas une veille.
                    and self._history and self._history[-1][1] > len(parsed)
                )
                if last_known is None and counter_now is None and self._history and (
                        self._history[-1][0] >= deadline or endormie):
                    last_known = self._history[-1][1]
                # feuilles_avant pas fiable (cf. _est_tardif) : rien a comparer.
                if self._est_tardif(tx, paiement_at):
                    last_known = None

                # PAS DE PREUVE, PAS D'ACCUSATION.
                # Jusqu'ici, faute de compteur on accusait quand meme : on
                # patchait anomalie='non_delivree' et on envoyait un SMS sans
                # la moindre donnee. C'est ce qui a produit les 13 fausses
                # alertes de MB-50 entre le 15 et le 18/11, ou le compteur de
                # la RX1 etait illisible (feuilles_avant ET feuilles_apres a
                # NULL sur les 13 transactions).
                #
                # Lire le compteur a 122 avant et 122 apres, c'est une preuve.
                # Ne rien avoir lu du tout, c'en est l'exact oppose. On se
                # tait : la transaction reste en attente et sera reexaminee
                # aux ticks suivants, jusqu'a sortir de la fenetre de
                # TX_LOOKBACK_S. Mieux vaut rater une vraie panne que crier au
                # loup — un gerant qui recoit des SMS injustifies finit par
                # tous les ignorer, y compris les vrais.
                #
                # Reste expose : l'imprimante en veille renvoie 0, filtre en
                # None. C'est le cas sur la RX1, dont la veille firmware n'est
                # pas desactivable (CyStat64 n'expose ni GetStandbyTime ni
                # SetStandbyTime). Ce garde est donc ce qui la protege des
                # fausses alertes nocturnes.
                if last_known is None:
                    if tx_id not in self._sans_preuve:
                        self._sans_preuve.add(tx_id)
                        try:
                            import activity_logger as alog
                            alog.log_generic(
                                "PRINTER_COUNTER",
                                f"phase4 SANS PREUVE tx={tx_id[:8]} "
                                f"deadline depassee de {ecart-FENETRE_VERIFICATION_S:.0f}s "
                                f"mais pas de releve fiable (aucun releve apres "
                                f"la deadline, ou feuilles_avant tardif) -> pas d'alerte",
                            )
                        except Exception:
                            pass
                    continue

                data = {"anomalie_impression": "non_delivree"}
                if last_known is not None:
                    data["feuilles_apres"] = last_known
                self._patch(tx_id, data)
                self._resolved.add(tx_id)
                self._creer_alerte_non_delivree(tx_id, tx.get("carte_4_derniers"), paiement_at)
                print(
                    f"[PRINTER_COUNTER] NON DELIVREE {tx_id[:8]} "
                    f"(feuilles_apres={last_known}, deadline depassee de "
                    f"{ecart-FENETRE_VERIFICATION_S:.0f}s)"
                )
                # v1.0.28.26 : trace phase 4 dans alertes.log
                try:
                    import activity_logger as alog
                    alog.log_generic(
                        "PRINTER_COUNTER",
                        f"phase4 NON_DELIVREE tx={tx_id[:8]} "
                        f"feuilles_apres={last_known} "
                        f"deadline_depassee={ecart-FENETRE_VERIFICATION_S:.0f}s",
                    )
                except Exception:
                    pass

    def close(self):
        self._printer.close()