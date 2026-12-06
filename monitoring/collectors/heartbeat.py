"""Heartbeat — collecte et envoie les données à Supabase (UPSERT).
Remplace remontee_finale_1.0.0.pyw."""

import concurrent.futures
from datetime import datetime
import requests
import supabase_client as supa
from .printer import lire_imprimante
from ..dnp_lock import PortOccupeParKapsule
from .system import lire_processus, lire_wifi, lire_wifi_signal, lire_disque, lire_appareil_photo, lire_versions


# Executeur dedie : 1 thread reutilise pour toutes les lectures imprimante.
# Si la DLL hang, on retourne le cache du dernier resultat valide
# pour eviter de faire passer une imprimante operationnelle pour deconnectee.
_PRINTER_EXEC = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="printer-reader")
_PRINTER_PENDING = [None]
_PRINTER_TIMEOUT_S = 8.0
_PRINTER_LAST_OK = [None]
_PRINTER_NULL = {
    "nom_imprimante": None,
    "serial_imprimante": None,
    "imprimante_statut": None,
    "imprimante_statut_code": None,
    "feuilles_restantes": None,
    "mode_coupe": None,
}


def _lire_imprimante_safe():
    """Lecture imprimante protegee par timeout. Si la DLL hang, on retourne le
    dernier resultat connu pour ne pas declencher de fausses alertes."""
    f = _PRINTER_PENDING[0]
    if f is not None and not f.done():
        return _rejouee(_PRINTER_LAST_OK[0])
    new_f = _PRINTER_EXEC.submit(lire_imprimante)
    _PRINTER_PENDING[0] = new_f
    try:
        result = new_f.result(timeout=_PRINTER_TIMEOUT_S)
        _PRINTER_LAST_OK[0] = result
        return result
    except concurrent.futures.TimeoutError:
        return _rejouee(_PRINTER_LAST_OK[0])
    except PortOccupeParKapsule:
        return _lecture_pendant_impression_kapsule()
    except Exception:
        return _rejouee(_PRINTER_LAST_OK[0])


def _rejouee(lecture):
    """Copie d'une lecture precedente, marquee comme REJOUEE (v1.0.28.34) :
    rien n'a ete lu ce cycle-ci. alertes_monitor ne doit pas la compter comme
    une seconde preuve (confirmation de la rupture a 3 feuilles). La clef est
    retiree du payload heartbeat."""
    res = dict(lecture) if lecture else _PRINTER_NULL.copy()
    res["_lecture_rejouee"] = True
    return res


def _lecture_pendant_impression_kapsule():
    """v1.0.28.33 : Kapsule imprime et tient le port DNP (mutex partage),
    l'agent n'a donc RIEN lu ce cycle-ci.

    On republie la derniere lecture uniquement si elle etait saine (code dans
    CODES_NORMAUX) : nom, compteur et capacite restent affiches sur le
    dashboard. Si elle ne l'etait pas ("Imprimante deconnectee", "Lecture
    impossible", code d'erreur...), on retire le statut : la rejouer
    compterait une seconde fois une lecture unique et pourrait confirmer une
    alerte critique (IMPRIMANTE_DECONNECT_CONFIRMATION_TICKS = 2) sans
    deuxieme preuve. Statut None = ni alerte, ni resolution."""
    from ..alertes.constants import CODES_NORMAUX
    res = _rejouee(_PRINTER_LAST_OK[0])
    if res.get("imprimante_statut_code") not in CODES_NORMAUX:
        res["imprimante_statut"] = None
        res["imprimante_statut_code"] = None
    return res


def collecter_donnees():
    """Collecte toutes les données de la borne."""
    _log_hb("collect: lire_imprimante (safe)...")
    imprimante = _lire_imprimante_safe()
    _log_hb(f"collect: lire_imprimante done statut={imprimante.get('imprimante_statut')} feuilles={imprimante.get('feuilles_restantes')}")
    _log_hb("collect: lire_processus...")
    processus = lire_processus()
    _log_hb("collect: lire_appareil_photo...")
    appareil = lire_appareil_photo()
    _log_hb("collect: lire_versions...")
    versions = lire_versions()
    _log_hb("collect: lire_wifi_signal...")
    speed, qualite = lire_wifi_signal()
    _log_hb("collect: done")

    return {
        **versions,
        **imprimante,
        **appareil,
        **processus,
        "ssid_wifi": lire_wifi(),
        "wifi_speed_mbps": speed,
        "wifi_qualite": qualite,
        "disque_libre_go": lire_disque(),
    }


def _log_hb(msg):
    import os
    try:
        path = os.path.join(os.path.expanduser("~"), ".mementoagent", "monitoring.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%H:%M:%S} {msg}\n")
    except Exception:
        pass


def envoyer_heartbeat(borne_id, donnees):
    """UPSERT dans la table heartbeats — une seule ligne par borne."""
    # Retirer les champs qui ne sont pas dans la table heartbeats. Un champ
    # sans colonne fait rejeter le POST en 400 et perdre le heartbeat (bug
    # observe MB-16/MB-31/MB-37 en v1.0.28.14 : agent vivant localement, aucun
    # HB n'arrivant a Supabase pendant >27 min).
    #
    # capacite_imprimante : ENVOYE depuis v1.0.28.32. La colonne
    # heartbeats.capacite_imprimante (integer, nullable) existe en prod depuis
    # le 18/11/2026. 400 pour une DS620, 700 pour une DS-RX1 : le dashboard web
    # en a besoin pour calculer le pourcentage papier, il avait 400 en dur et
    # affichait faux pour MB-50. Valeur null (bornes pas encore a jour) -> le
    # dashboard replie sur 400.
    #
    # imprimante_dll : ajoute en v1.0.28.30, sert uniquement a alertes_monitor
    # pour savoir si les codes de statut remontes sont ceux d'un modele valide
    # en production. Pas de colonne Supabase, donc a exclure comme les autres.
    # _lecture_rejouee (v1.0.28.34) : marqueur interne pour alertes_monitor.
    exclure = {"imprimante_statut_code", "wifi_speed_mbps", "wifi_qualite", "nom_imprimante", "imprimante_dll", "_lecture_rejouee"}
    data = {k: v for k, v in donnees.items() if k not in exclure}
    data["borne_id"] = borne_id
    data["timestamp"] = datetime.now().astimezone().isoformat()

    # Garde-fou : si Supabase refuse en 400 "Could not find column X in schema",
    # on retire ce champ du payload et on re-POST. Evite de perdre tous les
    # heartbeats quand une nouvelle colonne (ex. ruban_restant, capacite_imprimante)
    # est ajoutee cote agent avant d'etre ajoutee cote schema Supabase.
    import re
    for attempt in range(3):
        try:
            r = supa.http_post(
                f"{supa.SUPABASE_URL}/rest/v1/heartbeats?on_conflict=borne_id",
                headers=supa.HEADERS_UPSERT,
                json=data,
                timeout=10,
            )
            if r.status_code in (200, 201):
                _log_hb(f"heartbeat OK ({r.status_code})")
                return True
            body = r.text or ""
            # 400 "Could not find the 'FOO' column of 'heartbeats'" -> retire et retry
            if r.status_code == 400 and "could not find" in body.lower() and "column" in body.lower():
                m = re.search(r"'([^']+)' column of 'heartbeats'", body)
                if m and m.group(1) in data:
                    missing = m.group(1)
                    _log_hb(f"heartbeat 400 (col '{missing}' manquante), retry sans ce champ")
                    del data[missing]
                    continue
            _log_hb(f"heartbeat FAIL status={r.status_code} body={body[:300]}")
            return False
        except Exception as e:
            _log_hb(f"heartbeat EXCEPTION {type(e).__name__}: {e}")
            return False
    _log_hb("heartbeat FAIL max retries")
    return False
