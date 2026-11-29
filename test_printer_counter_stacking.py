"""Tests printer_counter.

Couverture :
  - Bug 'ne s'empile plus' (plusieurs paiements rapproches)
  - Bug 1 : feuilles_apres null quand DLL injoignable
  - Bug 2 : ordre des valeurs feuilles_apres (oldest = highest)
  - Bug 4 : decalage TZ (paiement_at UTC vs datetime.now() local)
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from datetime import datetime, timedelta, timezone
from collections import deque
from monitoring.printer_counter import PrinterCounterWatcher


class FakePrinter:
    """Imprimante simulee avec compteur controlable."""
    def __init__(self, initial=100, status=0x10001):
        self._counter = initial
        self._status = status  # 0x10001 = "En veille" par defaut
        self.h_port = 0
        self.dll = None
        self.name = "FAKE"
        self.port = "FAKE"

    def open(self):
        return True

    def read_counter(self):
        return self._counter

    def read_counter_and_status(self):
        return self._counter, self._status

    def close(self):
        pass

    def drop(self, n=1):
        self._counter -= n

    def set_status(self, status):
        self._status = status


class FakePrinterDead(FakePrinter):
    """Imprimante dont la DLL ne repond pas (simule un disconnect)."""
    def read_counter(self):
        return None

    def read_counter_and_status(self):
        return None, None


def make_watcher(printer):
    w = PrinterCounterWatcher.__new__(PrinterCounterWatcher)
    w._borne_id = "test-borne"
    w._nom_lieu = "Test Bar"
    w._printer = printer
    w._history = deque(maxlen=400)
    w._resolved = set()
    w._sans_preuve = set()
    w._on_print_started = None
    w._last_status_code = None
    w._failed_events = []
    # Mock le POST printer_events pour ne pas taper Supabase pendant les tests
    w._post_event = lambda payload: True
    # v1.0.28.26 : nouveaux attributs d'instrumentation
    w._tick_count = 0
    w._boot_logged = True  # skip le log boot dans les tests
    w._tick_log_interval = 20
    # v1.0.28.33 : une feuille = un paiement (pas d'amorce Supabase en test)
    w._niveau_attribue = None
    w._niveau_amorce = True
    return w


def install_fakes(watcher, pending, patches_log):
    state = {"pending": list(pending)}

    def fake_fetch():
        return [tx for tx in state["pending"] if tx["id"] not in watcher._resolved]

    def fake_patch(tx_id, data):
        patches_log.append((tx_id, data))
        for tx in state["pending"]:
            if tx["id"] == tx_id:
                tx.update(data)
        return True

    def fake_alerte(tx_id, carte_4_derniers=None, paiement_at=None):
        patches_log.append((tx_id, {"_alerte": "non_delivree"}))

    watcher._fetch_pending_transactions = fake_fetch
    watcher._patch = fake_patch
    watcher._creer_alerte_non_delivree = fake_alerte
    return state


def iso_utc(dt):
    """Format ISO UTC explicite, comme paiement_at en base."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# ===========================================================================
#  Tests anciens (empilement) — adaptes UTC
# ===========================================================================

def test_two_clients_one_print():
    """A et B paient. Une seule feuille sort. Seul A doit etre marque."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    pa_a = now - timedelta(seconds=10)
    pa_b = now - timedelta(seconds=5)

    w._history.append((pa_a - timedelta(seconds=1), 100))
    w._history.append((pa_b - timedelta(seconds=1), 100))

    pending = [
        {"id": "tx-A", "paiement_at": iso_utc(pa_a), "feuilles_avant": None},
        {"id": "tx-B", "paiement_at": iso_utc(pa_b), "feuilles_avant": None},
    ]
    patches = []
    install_fakes(w, pending, patches)

    printer.drop(1)
    w.tick()

    a_marked = any(p[0] == "tx-A" and p[1].get("impression_verifiee_papier") for p in patches)
    b_marked = any(p[0] == "tx-B" and p[1].get("impression_verifiee_papier") for p in patches)
    assert a_marked, "A devrait etre marque imprime"
    assert not b_marked, f"B NE devrait PAS etre marque. Patches: {patches}"
    print("[OK] test_two_clients_one_print")


def test_two_clients_two_prints_same_tick():
    """A et B paient. 2 baisses dans le tick. Les 2 marques sans anomalie."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    pa_a = now - timedelta(seconds=10)
    pa_b = now - timedelta(seconds=5)
    w._history.append((pa_a - timedelta(seconds=1), 100))
    w._history.append((pa_b - timedelta(seconds=1), 100))

    pending = [
        {"id": "tx-A", "paiement_at": iso_utc(pa_a), "feuilles_avant": None},
        {"id": "tx-B", "paiement_at": iso_utc(pa_b), "feuilles_avant": None},
    ]
    patches = []
    install_fakes(w, pending, patches)

    printer.drop(2)
    w.tick()

    a_marked = any(p[0] == "tx-A" and p[1].get("impression_verifiee_papier") for p in patches)
    b_marked = any(p[0] == "tx-B" and p[1].get("impression_verifiee_papier") for p in patches)
    a_anomalie = any(p[0] == "tx-A" and p[1].get("anomalie_impression") for p in patches)
    b_anomalie = any(p[0] == "tx-B" and p[1].get("anomalie_impression") for p in patches)
    assert a_marked and b_marked, "A et B devraient etre marques"
    assert not a_anomalie and not b_anomalie, "Pas d'anomalie pour 1 feuille chacun"
    print("[OK] test_two_clients_two_prints_same_tick")


def test_three_clients_one_print():
    """3 clients paient. 1 feuille sort. Seul le plus ancien est marque."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    pas = [now - timedelta(seconds=15-i*5) for i in range(3)]
    for pa in pas:
        w._history.append((pa - timedelta(seconds=1), 100))

    pending = [
        {"id": f"tx-{c}", "paiement_at": iso_utc(pas[i]), "feuilles_avant": None}
        for i, c in enumerate(["A", "B", "C"])
    ]
    patches = []
    install_fakes(w, pending, patches)

    printer.drop(1)
    w.tick()

    marked_ids = [p[0] for p in patches if p[1].get("impression_verifiee_papier")]
    assert marked_ids == ["tx-A"], f"Seul A devrait etre marque, got {marked_ids}"
    print("[OK] test_three_clients_one_print")


# ===========================================================================
#  Tests nouveaux fixes
# ===========================================================================

def test_bug2_feuilles_apres_in_correct_order():
    """Bug 2 : feuilles_apres pour le plus ancien doit etre le plus HAUT.
    Si A, B, C paient avec compteur a 100 puis baisse a 97 :
      - A imprime d'abord -> feuilles_apres = 99
      - B ensuite         -> feuilles_apres = 98
      - C en dernier      -> feuilles_apres = 97
    Avant le fix : A=97, B=98, C=99 (inverse)."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    pas = [now - timedelta(seconds=15-i*5) for i in range(3)]
    for pa in pas:
        w._history.append((pa - timedelta(seconds=1), 100))

    pending = [
        {"id": f"tx-{c}", "paiement_at": iso_utc(pas[i]), "feuilles_avant": None}
        for i, c in enumerate(["A", "B", "C"])
    ]
    patches = []
    install_fakes(w, pending, patches)

    printer.drop(3)  # 3 prints
    w.tick()

    # Extraire les feuilles_apres assignees (dernier patch par tx)
    feuilles_apres = {}
    for tx_id, data in patches:
        if "feuilles_apres" in data:
            feuilles_apres[tx_id] = data["feuilles_apres"]

    assert feuilles_apres.get("tx-A") == 99, f"A devrait avoir 99, got {feuilles_apres.get('tx-A')}"
    assert feuilles_apres.get("tx-B") == 98, f"B devrait avoir 98, got {feuilles_apres.get('tx-B')}"
    assert feuilles_apres.get("tx-C") == 97, f"C devrait avoir 97, got {feuilles_apres.get('tx-C')}"
    print(f"[OK] test_bug2_feuilles_apres_in_correct_order : A={feuilles_apres['tx-A']}, B={feuilles_apres['tx-B']}, C={feuilles_apres['tx-C']}")


def test_bug1_feuilles_apres_not_null_when_dll_dead():
    """Bug 1 : si DLL injoignable au tick deadline, feuilles_apres ne doit
    pas etre null. Fallback sur derniere valeur connue de l'historique."""
    printer = FakePrinterDead()  # DLL injoignable
    w = make_watcher(printer)

    # Historique avec une derniere valeur connue (lecture precedente reussie)
    # v1.0.28.33 : la valeur de repli doit avoir ete lue APRES la deadline
    # (paiement + 180 s) pour valoir preuve.
    last_known_ts = datetime.now(timezone.utc) - timedelta(seconds=5)
    w._history.append((last_known_ts, 150))  # derniere valeur connue = 150

    # Tx paye il y a > 180s -> deadline depassee
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=200)
    pending = [
        {"id": "tx-A", "paiement_at": iso_utc(pa), "feuilles_avant": 151},
    ]
    patches = []
    install_fakes(w, pending, patches)

    w.tick()

    # Le tick doit avoir marque non_delivree avec feuilles_apres = 150 (fallback)
    non_delivree_patches = [p for p in patches if p[1].get("anomalie_impression") == "non_delivree"]
    assert non_delivree_patches, "Devrait avoir une patch non_delivree"
    feuilles_apres = non_delivree_patches[0][1].get("feuilles_apres")
    assert feuilles_apres == 150, f"feuilles_apres devrait etre 150 (fallback historique), got {feuilles_apres}"
    print(f"[OK] test_bug1_feuilles_apres_not_null_when_dll_dead : feuilles_apres={feuilles_apres}")


def test_bug4_tz_no_false_non_delivree_on_fresh_tx():
    """Bug 4 : une tx fresh (10s) ne doit pas etre marquee non_delivree.
    Avant le fix : paiement_at UTC strippe vs datetime.now() local = +2h
    en CEST -> deadline 180s tirait immediatement."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    # Tx fresh, paye il y a 10s
    pa = now - timedelta(seconds=10)
    pending = [
        {"id": "tx-A", "paiement_at": iso_utc(pa), "feuilles_avant": 100},
    ]
    patches = []
    install_fakes(w, pending, patches)

    # Pas de baisse compteur (print pas encore sorti)
    w.tick()

    # Aucune patch ne doit avoir mis non_delivree
    non_delivree = [p for p in patches if p[1].get("anomalie_impression") == "non_delivree"]
    assert not non_delivree, f"Pas de non_delivree pour tx fresh. Patches: {patches}"
    print("[OK] test_bug4_tz_no_false_non_delivree_on_fresh_tx")


def test_bug4_tz_real_deadline_still_works():
    """Bug 4 : meme avec TZ fixe, une tx >180s sans baisse DOIT etre marquee
    non_delivree (regression check)."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)

    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=200)  # 200s > 180s
    pending = [
        {"id": "tx-A", "paiement_at": iso_utc(pa), "feuilles_avant": 100},
    ]
    patches = []
    install_fakes(w, pending, patches)

    w.tick()  # pas de baisse

    non_delivree = [p for p in patches if p[1].get("anomalie_impression") == "non_delivree"]
    assert non_delivree, f"Tx >180s sans baisse DOIT etre non_delivree. Patches: {patches}"
    feuilles_apres = non_delivree[0][1].get("feuilles_apres")
    assert feuilles_apres == 100, f"feuilles_apres devrait etre counter_now=100, got {feuilles_apres}"
    print(f"[OK] test_bug4_tz_real_deadline_still_works : non_delivree avec feuilles_apres={feuilles_apres}")


def test_bug_dnp_counter_zero_en_veille():
    """Bug DNP : quand la DS620 est en veille, GetMediaCounter renvoie 0
    au lieu du vrai compteur. Sans fix, on calcule un drop massif (353 -> 0
    = 353 photos fausses).

    Scenario : counter=353, puis 0 (veille), puis 353 (reveil).
    Aucun event printer_events avec photos_sorties > 0 ne doit etre
    insere : 0 = pas une vraie valeur, donc pas une vraie baisse."""
    printer = FakePrinter(initial=353)
    w = make_watcher(printer)

    # Capturer les events printer_events
    events_logged = []
    w._post_event = lambda payload: (events_logged.append(payload) or True)
    w._fetch_pending_transactions = lambda: []

    # Tick 1 : lecture normale 353
    w.tick()
    # Tick 2 : imprimante passe en veille -> compteur lit 0 (bug DNP)
    printer._counter = 0
    w.tick()
    # Tick 3 : imprimante se reveille -> compteur revient a 353
    printer._counter = 353
    w.tick()

    # Aucun event ne doit avoir photos_sorties = 353 (ni meme > 1)
    big_drops = [e for e in events_logged if e.get("photos_sorties", 0) > 1]
    assert not big_drops, (
        f"Aucun drop > 1 attendu, got {[(e['photos_sorties'], e['feuilles_restantes']) for e in big_drops]}"
    )
    # Et aucun event avec feuilles_restantes = 0 (= valeur en veille)
    zero_events = [e for e in events_logged if e.get("feuilles_restantes") == 0]
    assert not zero_events, (
        f"Aucun event avec feuilles=0 attendu (= valeur en veille). got {len(zero_events)}"
    )
    print(f"[OK] test_bug_dnp_counter_zero_en_veille : {len(events_logged)} events, aucun faux drop")


def test_bug_dnp_drop_garde_fou():
    """Garde-fou : un drop > MAX_DROP_PER_TICK est ignore (cas tordu ou
    la DLL retourne une valeur aberrante)."""
    printer = FakePrinter(initial=400)
    w = make_watcher(printer)
    events_logged = []
    w._post_event = lambda payload: (events_logged.append(payload) or True)
    w._fetch_pending_transactions = lambda: []

    w.tick()  # 400
    # Drop simule > seuil. counter=350 (valide > 0) mais 50 photos en 3s impossible
    printer._counter = 350
    w.tick()

    big_drops = [e for e in events_logged if e.get("photos_sorties", 0) > 1]
    assert not big_drops, f"Drop > MAX_DROP_PER_TICK devrait etre ignore, got {big_drops}"
    print(f"[OK] test_bug_dnp_drop_garde_fou : drop aberrant ignore")



def test_pas_de_preuve_pas_accusation():
    """GARDE-FOU v1.0.28.30 : sans AUCUNE donnee de compteur, on ne conclut
    pas "photo non sortie".

    C'est la cause directe des 13 fausses alertes de MB-50 entre le 15 et le
    18/11/2026 : la RX1 etait illisible, feuilles_avant et feuilles_apres
    etaient NULL sur les 13 transactions, et l'agent accusait quand meme au
    bout de 180 s. Le gerant a recu 13 SMS pour rien.

    Lire 122 avant et 122 apres, c'est une preuve. N'avoir rien lu du tout,
    c'est l'exact oppose."""
    printer = FakePrinterDead()      # compteur illisible
    w = make_watcher(printer)
    w._history.clear()               # et aucun historique : on ne sait RIEN

    now = datetime.now(timezone.utc)
    pending = [
        {"id": "tx-aveugle", "paiement_at": iso_utc(now - timedelta(seconds=200)),
         "feuilles_avant": None},
    ]
    patches = []
    install_fakes(w, pending, patches)

    w.tick()

    accusations = [p for p in patches
                   if p[1].get("anomalie_impression") == "non_delivree"
                   or p[1].get("_alerte") == "non_delivree"]
    assert not accusations, f"aucune accusation sans preuve, got {accusations}"
    assert "tx-aveugle" not in w._resolved,         "la tx doit rester en attente, pas etre classee"

    # Et des que le compteur redevient lisible, la detection reprend :
    # la meme transaction doit alors etre traitee normalement.
    w._history.append((now - timedelta(seconds=5), 150))  # releve apres la deadline
    w.tick()
    accusations = [p for p in patches
                   if p[1].get("anomalie_impression") == "non_delivree"]
    assert accusations, "avec une donnee de compteur, l'accusation doit repartir"
    assert accusations[0][1].get("feuilles_apres") == 150
    print("[OK] test_pas_de_preuve_pas_accusation : silence sans compteur, detection des qu'il revient")


# ===========================================================================
#  v1.0.28.33 : une feuille = un paiement, y compris d'un tick a l'autre
# ===========================================================================

def _marques(patches):
    return [p[0] for p in patches if p[1].get("impression_verifiee_papier")]


def _alertes(patches):
    return [p[0] for p in patches if p[1].get("_alerte") == "non_delivree"]


def test_mb50_22_11_meme_feuille_deux_paiements():
    """Rejeu du 22/11/2026 sur MB-50 (carte ••2406) : 3 paiements, 2 feuilles.
    Avant le fix, la feuille 427->426 validait le 2e paiement a un tick puis
    le 3e au tick suivant -> paiement sans photo valide, aucune alerte."""
    printer = FakePrinter(initial=428)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)

    # Tick 1 : paiement 1 (feuilles_avant 428), sa feuille sort -> 427.
    tx1 = {"id": "tx-1", "paiement_at": iso_utc(now - timedelta(seconds=150)), "feuilles_avant": 428}
    tx2 = {"id": "tx-2", "paiement_at": iso_utc(now - timedelta(seconds=100)), "feuilles_avant": 427}
    tx3 = {"id": "tx-3", "paiement_at": iso_utc(now - timedelta(seconds=30)), "feuilles_avant": 427}
    patches = []
    state = install_fakes(w, [tx1], patches)
    printer.drop(1)                      # 427
    w.tick()
    assert _marques(patches) == ["tx-1"], patches

    # Paiements 2 et 3 enregistres alors que le compteur est encore a 427.
    state["pending"] += [tx2, tx3]
    w.tick()
    assert _marques(patches) == ["tx-1"], "aucune feuille sortie, rien a valider"

    # Une seule feuille sort (celle du paiement 3 en realite) -> 426.
    printer.drop(1)                      # 426
    w.tick()
    w.tick()                             # tick suivant : c'est la que le bug frappait
    assert _marques(patches) == ["tx-1", "tx-2"], f"une seule feuille = un seul paiement, got {_marques(patches)}"

    # Deadline du dernier paiement depassee sans 2e feuille -> alerte.
    tx3["paiement_at"] = iso_utc(datetime.now(timezone.utc) - timedelta(seconds=200))
    w.tick()
    assert _alertes(patches) == ["tx-3"], f"le paiement en trop doit etre signale, got {patches}"
    print("[OK] test_mb50_22_11_meme_feuille_deux_paiements : 3 paiements / 2 feuilles -> 1 alerte")


def test_rafale_toutes_les_feuilles_sortent_en_plusieurs_ticks():
    """Non-regression : 3 paiements au meme feuilles_avant, 3 feuilles qui
    sortent une par une sur 3 ticks -> 3 validations, aucune alerte."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pending = [{"id": f"tx-{c}", "paiement_at": iso_utc(now - timedelta(seconds=30 - i)),
                "feuilles_avant": 100} for i, c in enumerate("ABC")]
    patches = []
    install_fakes(w, pending, patches)
    for _ in range(3):
        printer.drop(1)
        w.tick()
    assert _marques(patches) == ["tx-A", "tx-B", "tx-C"], _marques(patches)
    assert not _alertes(patches)
    apres = {p[0]: p[1]["feuilles_apres"] for p in patches if p[1].get("impression_verifiee_papier")}
    assert apres == {"tx-A": 99, "tx-B": 98, "tx-C": 97}, apres
    print("[OK] test_rafale_toutes_les_feuilles_sortent_en_plusieurs_ticks")


def test_nouveau_rouleau_reinitialise_le_niveau():
    """Apres un changement de rouleau (compteur qui remonte), l'ancien niveau
    attribue ne doit pas bloquer la validation des nouveaux paiements."""
    printer = FakePrinter(initial=700)
    w = make_watcher(printer)
    w._niveau_attribue = 12             # fin de l'ancien rouleau
    now = datetime.now(timezone.utc)
    patches = []
    install_fakes(w, [{"id": "tx-N", "paiement_at": iso_utc(now - timedelta(seconds=20)),
                       "feuilles_avant": 700}], patches)
    printer.drop(1)
    w.tick()
    assert _marques(patches) == ["tx-N"], patches
    print("[OK] test_nouveau_rouleau_reinitialise_le_niveau")


def test_amorce_apres_redemarrage():
    """Agent relance au milieu d'une rafale : l'amorce Supabase reprend le
    dernier niveau attribue (426) et la feuille 427->426 n'est pas redonnee."""
    printer = FakePrinter(initial=426)
    w = make_watcher(printer)
    w._niveau_amorce = False
    appels = []

    def fake_amorce():
        appels.append(1)
        w._niveau_amorce = True
        w._niveau_attribue = 426
    w._amorcer_niveau_attribue = fake_amorce
    now = datetime.now(timezone.utc)
    patches = []
    install_fakes(w, [{"id": "tx-3", "paiement_at": iso_utc(now - timedelta(seconds=30)),
                       "feuilles_avant": 427}], patches)
    w.tick()
    w.tick()
    assert appels == [1], "amorce une seule fois"
    assert not _marques(patches), f"feuille deja attribuee avant le redemarrage, got {patches}"
    print("[OK] test_amorce_apres_redemarrage")


def test_redemarrage_releve_tardif_pas_de_fausse_alerte():
    """Cas trouve en relecture : agent arrete ~1 min. A paie, sa feuille
    sort (101->100), B paie. Au redemarrage, pas d'historique : les deux
    feuilles_avant sont pris sur counter_now=100, celui de A APRES sa propre
    feuille. Puis la feuille de B sort (99). Les deux ont leur photo : aucune
    alerte ne doit partir."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    tx_a = {"id": "tx-A", "paiement_at": iso_utc(now - timedelta(seconds=60)), "feuilles_avant": None}
    tx_b = {"id": "tx-B", "paiement_at": iso_utc(now - timedelta(seconds=40)), "feuilles_avant": None}
    patches = []
    install_fakes(w, [tx_a, tx_b], patches)
    w.tick()                                  # snapshots tardifs a 100
    printer.drop(1)                           # feuille de B -> 99
    w.tick()
    w.tick()
    tx_a["paiement_at"] = iso_utc(datetime.now(timezone.utc) - timedelta(seconds=250))
    tx_b["paiement_at"] = iso_utc(datetime.now(timezone.utc) - timedelta(seconds=230))
    w.tick()
    assert not _alertes(patches), f"aucune fausse alerte, got {patches}"
    print("[OK] test_redemarrage_releve_tardif_pas_de_fausse_alerte")


def test_historique_garde_la_valeur_d_avant_le_trou():
    """Apres un long trou de lecture (veille, impression Kapsule), la derniere
    valeur d'avant le trou reste dans l'historique : un paiement fait pendant
    le trou est releve sur cette valeur, pas sur counter_now."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)
    vieux = datetime.now(timezone.utc) - timedelta(minutes=30)
    w._history.append((vieux, 100))
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=60)          # paye pendant le trou
    patches = []
    install_fakes(w, [{"id": "tx-T", "paiement_at": iso_utc(pa), "feuilles_avant": None}], patches)
    printer.drop(1)                           # sa feuille est deja sortie (99)
    w.tick()
    avant = [p[1]["feuilles_avant"] for p in patches if "feuilles_avant" in p[1] and p[0] == "tx-T"]
    assert avant and avant[0] == 100, f"releve sur la valeur d'avant le trou, got {avant}"
    assert _marques(patches) == ["tx-T"], patches
    print("[OK] test_historique_garde_la_valeur_d_avant_le_trou")


# ===========================================================================
#  v1.0.28.33 : cas de fausse alerte trouves en relecture (simulations)
# ===========================================================================

def test_releve_avant_deadline_ne_prouve_rien():
    """Kapsule tient le port pendant qu'il imprime la photo : compteur
    illisible au tick de la deadline. La derniere valeur d'historique date
    d'avant l'impression : elle ne prouve pas que la photo n'est pas sortie."""
    printer = FakePrinterDead()
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=185)
    w._history.append((pa - timedelta(seconds=1), 100))
    w._history.append((now - timedelta(seconds=20), 100))   # avant la deadline (now-5)
    patches = []
    install_fakes(w, [{"id": "tx-K", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    w.tick()
    assert not _alertes(patches), f"pas d'accusation sur un releve d'avant la deadline, got {patches}"
    print("[OK] test_releve_avant_deadline_ne_prouve_rien")


def test_nouveau_rouleau_pendant_un_trou():
    """Fin de rouleau (dernier releve 1), trou > 10 min, nouveau rouleau 700,
    un client paie pendant le changement, sa photo sort (699) : aucune alerte."""
    printer = FakePrinter(initial=700)
    w = make_watcher(printer)
    w._history.append((datetime.now(timezone.utc) - timedelta(minutes=30), 1))
    now = datetime.now(timezone.utc)
    tx = {"id": "tx-R", "paiement_at": iso_utc(now - timedelta(seconds=60)), "feuilles_avant": None}
    patches = []
    install_fakes(w, [tx], patches)
    w.tick()                    # 1re lecture 700 : nouveau rouleau
    printer.drop(1)
    w.tick()
    tx["paiement_at"] = iso_utc(datetime.now(timezone.utc) - timedelta(seconds=200))
    w.tick()
    # Paiement fait pendant le changement : impossible de savoir sur quel
    # rouleau il a ete releve -> ni validation ni accusation (jamais de
    # fausse alerte).
    assert not _alertes(patches), patches
    print("[OK] test_nouveau_rouleau_pendant_un_trou")


def test_releve_sur_ancien_rouleau_photo_sur_le_nouveau():
    """Paiement releve a 1 juste avant le changement de rouleau, photo
    imprimee apres (700 -> 699) : validee, pas d'alerte."""
    printer = FakePrinter(initial=1)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    tx = {"id": "tx-O", "paiement_at": iso_utc(now - timedelta(seconds=30)), "feuilles_avant": None}
    w._history.append((now - timedelta(seconds=40), 1))
    patches = []
    install_fakes(w, [tx], patches)
    w.tick()                    # feuilles_avant = 1
    printer._counter = 700
    w.tick()
    printer.drop(1)
    w.tick()
    assert _marques(patches) == ["tx-O"], patches
    assert not _alertes(patches)
    print("[OK] test_releve_sur_ancien_rouleau_photo_sur_le_nouveau")


def test_tardif_ne_bloque_pas_les_suivants():
    """A releve tardivement (apres sa propre feuille) ne doit pas bloquer B,
    releve correctement, dont la feuille est sortie : B valide, aucune alerte."""
    printer = FakePrinter(initial=99)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    w._history.append((now - timedelta(seconds=50), 100))
    tx_a = {"id": "tx-A", "paiement_at": iso_utc(now - timedelta(seconds=120)), "feuilles_avant": None}
    tx_b = {"id": "tx-B", "paiement_at": iso_utc(now - timedelta(seconds=40)), "feuilles_avant": None}
    patches = []
    install_fakes(w, [tx_a, tx_b], patches)
    w.tick()
    assert "tx-B" in _marques(patches), patches
    tx_a["paiement_at"] = iso_utc(datetime.now(timezone.utc) - timedelta(seconds=250))
    w.tick()
    assert not _alertes(patches), f"A tardif ne doit jamais etre accuse, got {patches}"
    print("[OK] test_tardif_ne_bloque_pas_les_suivants")


def test_lecture_parasite_ne_reouvre_pas_la_double_attribution():
    """22/11 rejoue avec une lecture parasite 430 entre deux ticks : la meme
    feuille ne doit toujours valider qu'un seul paiement."""
    printer = FakePrinter(initial=427)
    w = make_watcher(printer)
    w._niveau_attribue = 427
    now = datetime.now(timezone.utc)
    pending = [
        {"id": "tx-2", "paiement_at": iso_utc(now - timedelta(seconds=100)), "feuilles_avant": 427},
        {"id": "tx-3", "paiement_at": iso_utc(now - timedelta(seconds=30)), "feuilles_avant": 427},
    ]
    patches = []
    install_fakes(w, pending, patches)
    printer.drop(1)             # 426
    w.tick()
    printer._counter = 430      # lecture parasite
    w.tick()
    printer._counter = 426
    w.tick()
    assert _marques(patches) == ["tx-2"], _marques(patches)
    print("[OK] test_lecture_parasite_ne_reouvre_pas_la_double_attribution")


def test_paiement_d_avant_le_redemarrage_jamais_accuse():
    """Tx payee avant le demarrage du process (feuilles_avant ecrit par le
    process precedent, peut-etre trop tard) : jamais d'alerte."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)
    w._demarrage_utc = datetime.now(timezone.utc)
    pa = w._demarrage_utc - timedelta(seconds=200)
    patches = []
    install_fakes(w, [{"id": "tx-P", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    w.tick()
    assert not _alertes(patches), patches
    print("[OK] test_paiement_d_avant_le_redemarrage_jamais_accuse")


def test_rouleau_entame_remis_pas_de_fausse_alerte():
    """Rouleau a 350 remplace par un rouleau a 400 (+50 seulement). Avant le
    fix, l'ancien niveau restait en place et chaque paiement suivant etait
    accuse a tort."""
    printer = FakePrinter(initial=350)
    w = make_watcher(printer)
    w._niveau_attribue = 350
    w._history.append((datetime.now(timezone.utc) - timedelta(seconds=60), 350))
    printer._counter = 400
    w.tick(); w.tick()                     # saut confirme : nouveau rouleau
    now = datetime.now(timezone.utc)
    txs = [{"id": f"tx-{i}", "paiement_at": iso_utc(now - timedelta(seconds=1)), "feuilles_avant": None} for i in range(2)]
    patches = []
    st = install_fakes(w, txs[:1], patches)
    w.tick(); printer.drop(1); w.tick()
    st["pending"].append(txs[1]); w.tick(); printer.drop(1); w.tick()
    assert _marques(patches) == ["tx-0", "tx-1"], patches
    assert not _alertes(patches)
    print("[OK] test_rouleau_entame_remis_pas_de_fausse_alerte")


class FakePrinterEndormie(FakePrinter):
    """Port ouvert, compteur a 0 (RX1 endormie) -> lu comme None, raison 'veille'."""
    derniere_lecture = "veille"

    def read_counter_and_status(self):
        return None, 0x10001


def test_rx1_endormie_photo_jamais_envoyee_alerte():
    """RX1 rendormie, photo jamais envoyee : la derniere valeur connue vaut
    preuve (rien n'imprime), l'alerte doit partir."""
    printer = FakePrinterEndormie(initial=100)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=200)
    w._history.append((pa - timedelta(seconds=30), 100))
    patches = []
    w._trou = False                        # derniere vraie valeur lue sans trou depuis
    install_fakes(w, [{"id": "tx-Z", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    for _ in range(19):
        w.tick()
    assert not _alertes(patches), "moins de 60 s de veille ne suffit pas"
    w.tick()
    assert _alertes(patches) == ["tx-Z"], patches
    print("[OK] test_rx1_endormie_photo_jamais_envoyee_alerte")


def test_veille_apres_un_trou_ne_prouve_rien():
    """Port occupe (Kapsule imprime, la feuille sort pendant ce temps), puis
    compteur a 0 : la valeur d'avant le trou ne prouve rien."""
    printer = FakePrinterEndormie(initial=100)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=200)
    w._history.append((pa - timedelta(seconds=30), 100))
    w._trou = True                         # un tick 'occupe' a eu lieu depuis
    patches = []
    install_fakes(w, [{"id": "tx-V", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    for _ in range(25):
        w.tick()
    assert not _alertes(patches), patches
    print("[OK] test_veille_apres_un_trou_ne_prouve_rien")


def test_saut_non_confirme_n_est_pas_une_preuve():
    """Une lecture parasite au tick de la deadline ne doit pas etre remplacee
    par l'ancienne valeur et servir de preuve (la feuille vient de sortir)."""
    printer = FakePrinter(initial=99)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=183)
    w._history.append((pa - timedelta(seconds=5), 100))
    w._history.append((now - timedelta(seconds=10), 100))   # avant la deadline
    printer._counter = 140                                   # parasite
    patches = []
    install_fakes(w, [{"id": "tx-S", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    w.tick()
    assert not _alertes(patches), patches
    printer._counter = 99                                    # vraie valeur : feuille sortie
    w.tick()
    assert _marques(patches) == ["tx-S"] and not _alertes(patches), patches
    print("[OK] test_saut_non_confirme_n_est_pas_une_preuve")


def test_valeur_kapsule_mesuree_avant_deadline_pas_preuve():
    """health.json : la valeur relue apres la deadline a ete MESUREE par
    Kapsule avant (il ne rafraichit pas pendant une impression). Pas de
    preuve -> pas d'alerte ; des que Kapsule publie une mesure posterieure
    montrant la baisse, la tx est validee."""
    printer = FakePrinter(initial=100)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=185)
    printer.derniere_mesure_at = pa + timedelta(seconds=150)   # avant la deadline
    patches = []
    install_fakes(w, [{"id": "tx-J", "paiement_at": iso_utc(pa), "feuilles_avant": 100}], patches)
    w.tick()
    assert not _alertes(patches), patches
    printer.drop(1)
    printer.derniere_mesure_at = now
    w.tick()
    assert _marques(patches) == ["tx-J"] and not _alertes(patches), patches
    print("[OK] test_valeur_kapsule_mesuree_avant_deadline_pas_preuve")


def test_meme_mesure_kapsule_relue_ne_confirme_pas_un_saut():
    """health.json : une seule mesure aberrante relue a chaque tick (Kapsule
    ne rafraichit que toutes les ~15 s) ne confirme pas un changement de
    rouleau ; deux mesures distinctes, si."""
    printer = FakePrinter(initial=300)
    w = make_watcher(printer)
    w._fetch_pending_transactions = lambda: []
    t0 = datetime.now(timezone.utc)
    printer.derniere_mesure_at = t0
    w.tick()
    printer._counter = 360
    printer.derniere_mesure_at = t0 + timedelta(seconds=15)
    w.tick(); w.tick(); w.tick()           # meme mesure relue 3 fois
    assert w._history[-1][1] == 300, list(w._history)
    printer.derniere_mesure_at = t0 + timedelta(seconds=30)
    w.tick()                               # 2e mesure distincte : confirme
    assert w._history[-1][1] == 360, list(w._history)
    print("[OK] test_meme_mesure_kapsule_relue_ne_confirme_pas_un_saut")


def test_fin_de_rouleau_pas_de_fausse_alerte():
    """Derniere feuille du rouleau : compteur 1 -> 0. Un 0 en 'Fin de papier'
    n'est pas une veille (lecture 'inconnu') : la derniere valeur connue (1)
    ne doit pas faire accuser la photo qui vient de sortir."""
    class FinPapier(FakePrinter):
        derniere_lecture = "inconnu"

        def read_counter_and_status(self):
            return None, 0x10008
    printer = FinPapier(initial=1)
    w = make_watcher(printer)
    now = datetime.now(timezone.utc)
    pa = now - timedelta(seconds=200)
    w._history.append((pa - timedelta(seconds=10), 1))
    w._trou = False
    patches = []
    install_fakes(w, [{"id": "tx-F", "paiement_at": iso_utc(pa), "feuilles_avant": 1}], patches)
    for _ in range(25):
        w.tick()
    assert not _alertes(patches), patches
    print("[OK] test_fin_de_rouleau_pas_de_fausse_alerte")


def test_lecture_parasite_isolee_ignoree():
    """Une seule lecture aberrante (haute ou tres basse) n'entre pas dans
    l'historique et ne compte pas comme une impression."""
    printer = FakePrinter(initial=300)
    w = make_watcher(printer)
    events = []
    w._post_event = lambda payload: (events.append(payload) or True)
    w._fetch_pending_transactions = lambda: []
    w.tick()
    printer._counter = 340; w.tick()       # parasite haute
    printer._counter = 300; w.tick()
    printer._counter = 250; w.tick()       # parasite basse (-50)
    printer._counter = 300; w.tick()
    assert [v for _, v in w._history] == [300, 300, 300], list(w._history)
    assert not [e for e in events if e.get("photos_sorties", 0) > 0], events
    print("[OK] test_lecture_parasite_isolee_ignoree")


def test_rouleau_plus_bas_historique_debloque():
    """Rouleau plus bas remis (300 -> 120) : apres confirmation, l'historique
    suit la nouvelle valeur au lieu de rester gele a 300."""
    printer = FakePrinter(initial=300)
    w = make_watcher(printer)
    w._fetch_pending_transactions = lambda: []
    w.tick()
    printer._counter = 120
    w.tick(); w.tick()
    printer.drop(1); w.tick()
    assert w._history[-1][1] == 119, list(w._history)
    print("[OK] test_rouleau_plus_bas_historique_debloque")


if __name__ == "__main__":
    test_two_clients_one_print()
    test_two_clients_two_prints_same_tick()
    test_three_clients_one_print()
    test_bug2_feuilles_apres_in_correct_order()
    test_bug1_feuilles_apres_not_null_when_dll_dead()
    test_bug4_tz_no_false_non_delivree_on_fresh_tx()
    test_bug4_tz_real_deadline_still_works()
    test_bug_dnp_counter_zero_en_veille()
    test_bug_dnp_drop_garde_fou()
    test_pas_de_preuve_pas_accusation()
    test_mb50_22_11_meme_feuille_deux_paiements()
    test_rafale_toutes_les_feuilles_sortent_en_plusieurs_ticks()
    test_nouveau_rouleau_reinitialise_le_niveau()
    test_amorce_apres_redemarrage()
    test_redemarrage_releve_tardif_pas_de_fausse_alerte()
    test_historique_garde_la_valeur_d_avant_le_trou()
    test_releve_avant_deadline_ne_prouve_rien()
    test_nouveau_rouleau_pendant_un_trou()
    test_releve_sur_ancien_rouleau_photo_sur_le_nouveau()
    test_tardif_ne_bloque_pas_les_suivants()
    test_lecture_parasite_ne_reouvre_pas_la_double_attribution()
    test_paiement_d_avant_le_redemarrage_jamais_accuse()
    test_rouleau_entame_remis_pas_de_fausse_alerte()
    test_rx1_endormie_photo_jamais_envoyee_alerte()
    test_veille_apres_un_trou_ne_prouve_rien()
    test_saut_non_confirme_n_est_pas_une_preuve()
    test_valeur_kapsule_mesuree_avant_deadline_pas_preuve()
    test_meme_mesure_kapsule_relue_ne_confirme_pas_un_saut()
    test_fin_de_rouleau_pas_de_fausse_alerte()
    test_lecture_parasite_isolee_ignoree()
    test_rouleau_plus_bas_historique_debloque()
    print("\nTous les tests OK !")
