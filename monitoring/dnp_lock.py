"""Verrous autour du port DNP (DLL Cx2Stat64 / CyStat64).

1. DNP_PORT_LOCK (dans le process agent)
   La DLL DNP n'expose qu'un seul handle port a la fois : si le collector
   heartbeat (printer.py, toutes les 60s) et le PrinterCounterWatcher
   (printer_counter.py, toutes les 3s) font PortInitialize() en meme temps,
   le second echoue -> l'agent interprete comme 'Imprimante deconnectee'
   alors qu'elle marche. Ce lock serialise leurs acces.

2. port_dnp_partage() (entre l'agent ET Kapsule)  — v1.0.28.33
   Kapsule ouvre lui aussi le port DNP : pendant l'impression (reglage de la
   coupe + attente de la feuille), dans sa sonde d'imprimante et pour publier
   le compteur dans health.json. Accord avec le dev Kapsule du 27/11/2026 :
   les deux programmes prennent le mutex Windows nomme MUTEX_PORT_DNP autour
   de TOUT acces au port. Kapsule le garde pendant toute une impression
   (attente max 10 s de son cote) ; l'agent ne fait que des lectures de
   quelques ms et n'attend que PORT_DNP_ATTENTE_MS : s'il n'obtient pas le
   mutex, il saute sa lecture (le compteur sera relu au tick suivant, et sans
   lecture l'agent n'accuse jamais : "pas de preuve, pas d'accusation").

   Le signal 'state: printing' de health.json ne suffisait pas : il n'est
   reecrit que toutes les 7 s, l'agent lisait toutes les 3 s.

   Process tue en tenant le mutex : Windows le libere (WAIT_ABANDONED), que
   l'on traite comme "acquis". Aucun blocage permanent possible.
   Mutex indisponible (hors Windows, API en echec) : on laisse passer, comme
   avant cette version — le verrou ne doit jamais rendre l'agent aveugle.
"""

import contextlib
import platform
import threading

# RLock (re-entrant) : un meme thread peut prendre le lock plusieurs fois
# (necessaire car read_counter_and_status englobe open() + close() qui
# prennent aussi le lock chacun).
DNP_PORT_LOCK = threading.RLock()

# Nom convenu avec Kapsule. NE PAS MODIFIER sans le changer aussi cote Kapsule.
# "Local\" : agent et Kapsule tournent dans la meme session utilisateur.
MUTEX_PORT_DNP = "Local\\MementoKapsule_DNP_Port"
PORT_DNP_ATTENTE_MS = 300

class PortOccupeParKapsule(Exception):
    """Levee par le collecteur heartbeat quand Kapsule tient le port.
    Le heartbeat la rattrape et republie la derniere lecture valide : un
    port occupe par une impression n'est PAS une imprimante deconnectee."""


_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102

_handle_mutex = None
_handle_lock = threading.Lock()
_echec_trace = False


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k.ReleaseMutex.restype = wintypes.BOOL
    return k


def _mutex():
    """Handle du mutex partage, cree une fois pour toute la vie du process
    (le garder ouvert evite qu'il disparaisse entre deux lectures). None si
    indisponible."""
    global _handle_mutex
    if platform.system() != "Windows":
        return None
    with _handle_lock:
        if _handle_mutex is None:
            try:
                h = _kernel32().CreateMutexW(None, False, MUTEX_PORT_DNP)
                _handle_mutex = h or None
            except Exception:
                _handle_mutex = None
            if _handle_mutex is None:
                # Une seule trace (la creation est retentee a chaque appel) :
                # sans mutex, l'agent n'est plus coordonne avec Kapsule.
                global _echec_trace
                if not _echec_trace:
                    _echec_trace = True
                    try:
                        import activity_logger as alog
                        alog.log_generic("DNP_PORT", "mutex partage indisponible, acces non coordonnes avec Kapsule")
                    except Exception:
                        pass
        return _handle_mutex


@contextlib.contextmanager
def port_dnp_partage(attente_ms=PORT_DNP_ATTENTE_MS):
    """Prend le mutex partage avec Kapsule. Produit True si l'agent peut
    ouvrir le port, False si Kapsule le tient (lecture a sauter).

    A utiliser APRES DNP_PORT_LOCK, dans le meme thread que l'acces au port
    (un mutex Windows appartient au thread qui l'a pris)."""
    h = _mutex()
    if h is None:
        yield True
        return
    k = _kernel32()
    try:
        r = k.WaitForSingleObject(h, int(attente_ms))
    except Exception:
        yield True
        return
    if r == _WAIT_TIMEOUT:
        _noter_port_occupe()
        yield False
        return
    acquis = r in (_WAIT_OBJECT_0, _WAIT_ABANDONED)
    try:
        # WAIT_FAILED ou code inattendu : on laisse passer (comportement
        # d'avant v1.0.28.33) plutot que de rendre l'agent aveugle.
        yield True
    finally:
        if acquis:
            try:
                k.ReleaseMutex(h)
            except Exception:
                pass


_occupe_compteur = 0


def _noter_port_occupe():
    """Trace dans alertes.log, au plus une ligne toutes les 100 occurrences,
    pour savoir a distance si Kapsule tient souvent le port."""
    global _occupe_compteur
    _occupe_compteur += 1
    if _occupe_compteur == 1 or _occupe_compteur % 100 == 0:
        try:
            import activity_logger as alog
            alog.log_generic(
                "DNP_PORT",
                f"port tenu par Kapsule, lecture agent sautee (x{_occupe_compteur})",
            )
        except Exception:
            pass
