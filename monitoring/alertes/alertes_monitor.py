"""Détection d'alertes — remplace twilio_1.0.0.pyw.
Vérifie les données collectées et crée/résout des alertes dans Supabase.
Inclut les 6 types manquants : camera, borne_hors_ligne, crash_dslrbooth,
disque_bas, disque_plein, crash_relance."""

from datetime import datetime, time as dtime
import requests
import supabase_client as supa

# Callbacks
_on_alerte_changed = None
_on_alerte_critique = None  # Appelé avec (True/False) quand une alerte critique apparaît/disparaît

def set_on_alerte_changed(callback):
    global _on_alerte_changed
    _on_alerte_changed = callback

def set_on_alerte_critique(callback):
    global _on_alerte_critique
    _on_alerte_critique = callback
from .constants import (
    ALERTES_CRITIQUES, ALERTES_WARNING, CODES_NORMAUX,
    SEUIL_ERREUR_MECANIQUE, SEUIL_PAPIER_BAS, SEUIL_PAPIER_RUPTURE,
    SEUIL_DISQUE_BAS, SEUIL_DISQUE_PLEIN,
    TOUS_TYPES_ALERTES,
)


_horaires_cache = None


def set_horaires_cache(horaires_data):
    """Met à jour le cache horaires depuis l'app (quand on modifie dans Paramètres)."""
    global _horaires_cache
    _horaires_cache = horaires_data


def _est_dans_horaires(borne_id):
    """Vérifie si on est dans les horaires d'ouverture du bar.
    Charge une seule fois depuis Supabase au démarrage. Après, c'est l'app qui met à jour."""
    global _horaires_cache
    if _horaires_cache is None:
        _horaires_cache = supa.get_horaires(borne_id)

    try:
        horaires = _horaires_cache
        if not horaires:
            return True  # Pas d'horaires → toujours actif

        now = datetime.now()
        jour = now.weekday()  # 0=lundi, 6=dimanche

        # Trouver l'horaire du jour
        for h in horaires:
            if h.get("jour") == jour:
                if h.get("ferme"):
                    return False  # Bar fermé aujourd'hui

                ouverture = h.get("ouverture", "")
                fermeture = h.get("fermeture", "")
                if not ouverture or not fermeture:
                    return True

                # Parser HH:MM
                oh, om = int(ouverture[:2]), int(ouverture[3:5])
                fh, fm = int(fermeture[:2]), int(fermeture[3:5])

                t_now = now.hour * 60 + now.minute
                t_open = oh * 60 + om
                t_close = fh * 60 + fm

                # Cas normal : 17:00 - 23:00
                if t_close > t_open:
                    return t_open <= t_now <= t_close

                # Cas nuit : 17:00 - 02:00 (fermeture le lendemain)
                # On est dans les horaires si: après ouverture OU avant fermeture
                return t_now >= t_open or t_now <= t_close

        return True  # Jour pas trouvé → actif par défaut

    except Exception:
        return True  # En cas d'erreur → actif par défaut


# Cache local des alertes ouvertes — évite les GET à chaque cycle
_alertes_ouvertes = set()
_alertes_cache_loaded = False

# Compteur de confirmation pour "imprimante deconnectee" : nombre de heartbeats
# consecutifs ou GetStatus a retourne 0x80000000 (ou statut texte "deconnectee").
# Une seule lecture isolee a 0x80000000 (= imprimante busy, conflit DLL avec le
# printer_counter qui poll aussi, ou USB transient) creait jusqu'a present une
# alerte critique + SMS, auto-resolue ~75s plus tard au heartbeat suivant.
# Pattern observe : 10 fausses alertes de 70-96s sur 4 jours en juin 2026.
# Maintenant on attend N ticks confirmes avant de creer l'alerte.
_imprimante_disconnect_ticks = 0
IMPRIMANTE_DECONNECT_CONFIRMATION_TICKS = 2
# v1.0.28.34 : heartbeats consecutifs a <= SEUIL_PAPIER_RUPTURE feuilles avant
# de declencher la rupture (une lecture parasite ne bloque pas la borne).
_papier_rupture_ticks = 0
PAPIER_RUPTURE_CONFIRMATION_TICKS = 2

# Dernier code de statut non interprete deja journalise. Evite de reecrire la
# meme ligne a chaque heartbeat quand le code est stable (~1 400/jour sinon).
_dernier_code_non_interprete = None

# Meme pattern pour camera_deconnectee : appareil_connecte=False sur une seule
# lecture isolee (USB transient, lecture WIA ratee) declenchait l'alerte +
# SMS. Constate sur MB-18 et MB-29 le 19/06 a ~5h d'intervalle.
_camera_disconnect_ticks = 0
CAMERA_DECONNECT_CONFIRMATION_TICKS = 2

# Snooze de la page rupture : timestamp Unix jusqu'auquel elle ne se re-affiche
# pas, meme si une alerte critique reste ouverte. Set par snooze_rupture() quand
# le tech valide le PIN. 0 = pas en snooze. NE PERSISTE PAS au reboot (in-memory),
# de sorte qu'un reboot reaffiche immediatement la rupture.
_rupture_snoozed_until = 0.0
RUPTURE_SNOOZE_SEC = 300  # 5 minutes


def _charger_cache_alertes(borne_id):
    """Charge les alertes ouvertes depuis Supabase une seule fois au démarrage.

    Si des alertes visuellement critiques sont encore ouvertes en base, on
    reaffiche IMMEDIATEMENT la page rupture (sans nouveau SMS — on rappelle
    juste le callback Qt visuel, pas _creer_alerte). Cela couvre le cas
    'reboot agent alors qu'une alerte critique etait en cours'.

    Bug v1.0.24.8 et avant : `_alertes_cache_loaded = True` etait set meme
    si la requete Supabase echouait (reseau pas pret au boot Windows).
    Cache vide pour toute la session -> resolutions ulterieures skipees
    -> alertes restees ouvertes indefiniment. Fix : on ne marque le cache
    comme charge que si la requete reussit, sinon on retentera."""
    global _alertes_ouvertes, _alertes_cache_loaded
    if _alertes_cache_loaded:
        return
    try:
        r = supa.http_get(
            f"{supa.SUPABASE_URL}/rest/v1/alertes"
            f"?borne_id=eq.{borne_id}&statut=eq.ouverte&select=type",
            headers=supa.HEADERS, timeout=10,
        )
        if r.status_code == 200:
            _alertes_ouvertes = {a["type"] for a in r.json()}
            print(f"  [CACHE] Alertes ouvertes: {_alertes_ouvertes}")
            # Re-affichage immediat de la rupture au reboot si critiques en cours.
            critiques = _alertes_ouvertes - _TYPES_WARNING_VISUEL
            if critiques and _on_alerte_critique:
                _on_alerte_critique(True)
                print(f"  [CACHE] Re-affichage rupture au boot (critiques: {critiques})")
            _alertes_cache_loaded = True
        else:
            print(f"  [CACHE] Echec chargement (status {r.status_code}), retry au prochain tick")
    except Exception as e:
        print(f"  [CACHE] Echec chargement ({type(e).__name__}), retry au prochain tick")


def snooze_rupture(seconds=RUPTURE_SNOOZE_SEC):
    """Cache la page rupture pour `seconds` (defaut RUPTURE_SNOOZE_SEC = 5 min).

    Appele par rupture_screen.py quand le tech valide le PIN. NE TOUCHE PAS
    a l'alerte en base ni au cache _alertes_ouvertes — la page reviendra
    automatiquement quand le snooze expire SI l'alerte est toujours ouverte
    (check_rupture_resume), et reste cachee si l'agent a entre-temps detecte
    que la cause physique a disparu (= _resoudre_alertes appele)."""
    global _rupture_snoozed_until
    import time as _t
    _rupture_snoozed_until = _t.time() + seconds
    print(f"  [RUPTURE] Snoozee pour {seconds}s par validation PIN")


def check_rupture_resume():
    """Appele tous les ~60s par engine.py. Si le snooze a expire ET qu'il
    reste au moins une alerte critique en cache, on rappelle le callback
    pour re-afficher la rupture. Aucun SMS n'est envoye (pas d'INSERT
    Supabase, juste l'affichage visuel)."""
    import time as _t
    if _t.time() < _rupture_snoozed_until:
        return  # encore en snooze
    critiques = _alertes_ouvertes - _TYPES_WARNING_VISUEL
    if critiques and _on_alerte_critique:
        _on_alerte_critique(True)


def _alerte_deja_ouverte(borne_id, type_alerte):
    """Vérifie si une alerte est déjà ouverte — cache local, pas de requête Supabase."""
    _charger_cache_alertes(borne_id)
    return type_alerte in _alertes_ouvertes


# Types visuellement "warning" : affichés en orange, PAS de page rupture
# Mais envoyés comme "critique" à Supabase pour déclencher le SMS
_TYPES_WARNING_VISUEL = {"surchauffe", "papier_bas", "disque_bas", "coupe_incoherente", "crash_relance", "borne_hors_ligne", "impression_non_delivree", "drive_deconnecte", "drive_sync_cassee", "borne_eteinte_3_jours", "kapsule_crash", "kapsule_ferme", "kapsule_exe_absent", "kapsule_health_illisible", "kapsule_fige", "kapsule_mauvaise_borne"}

# Types envoyés à Supabase en gravité "warning" au lieu de "critique" :
# affichés sur le dashboard mais NE DECLENCHENT PAS le SMS. Les alertes
# Drive sont majoritairement de faux positifs / hiccups transitoires qui
# se resolvent d'eux-memes -> pas de valeur ajoutee d'alerter par SMS.
_TYPES_NO_SMS = {"drive_deconnecte", "drive_sync_cassee", "kapsule_fige", "kapsule_mauvaise_borne"}


def _creer_alerte(borne_id, type_alerte, source, message, gravite="critique"):
    try:
        # Gravité visuelle (orange ou rouge sur l'UI)
        gravite_visuelle = "warning" if type_alerte in _TYPES_WARNING_VISUEL else "critique"

        # Gravite reellement envoyee a Supabase (ce qui declenche ou non le SMS
        # via le trigger pg_net). On la calcule ici pour que le log soit honnete.
        gravite_supabase_log = "warning" if type_alerte in _TYPES_NO_SMS else "critique"

        # 1. D'ABORD mettre à jour l'app (cache + UI + écran rupture)
        _alertes_ouvertes.add(type_alerte)
        print(f"  [ALERTE] {type_alerte} créée — visuel={gravite_visuelle}, supabase={gravite_supabase_log}")

        import activity_logger as alog
        icon_map = {
            "capot_ouvert": "alert_capot_ouvert.svg",
            "bourrage_papier": "alert_bourrage_papier.svg",
            "fin_papier": "alert_fin_de_papier.svg",
            "fin_ruban": "alert_fin_de_papier.svg",
            "erreur_ruban": "alert_erreur_ruban.svg",
            "erreur_donnees": "alert_erreur_donnees.svg",
            "bac_chutes_plein": "alert_disque_plein_new.svg",
            "erreur_mecanique": "alert_erreur_mecanique.svg",
            "crash_dslrbooth": "alert_crash_dslrbooth.svg",
            "crash_cashinterface": "alert_crash_dslrbooth.svg",
            "imprimante_deconnectee": "alert_erreur_mecanique.svg",
            "camera_deconnectee": "icon_camera_deconnectee.svg",
            "borne_hors_ligne": "icon_borne_hors_ligne.svg",
            "surchauffe": "icon_surchauffe.svg",
            "papier_bas": "icon_papier_bas.svg",
            "disque_bas": "icon_disque_bas.svg",
            "disque_plein": "alert_disque_plein_new.svg",
            "coupe_incoherente": "icon_coupe_incoherente.svg",
            "kapsule_crash": "alert_crash_dslrbooth.svg",
            "kapsule_ferme": "alert_crash_dslrbooth.svg",
            "kapsule_exe_absent": "alert_erreur_mecanique.svg",
            "kapsule_health_illisible": "alert_erreur_mecanique.svg",
            "kapsule_fige": "alert_crash_dslrbooth.svg",
            "kapsule_mauvaise_borne": "alert_erreur_donnees.svg",
        }
        alog.log_alerte_creee(type_alerte, gravite_visuelle, source, message, borne_id)
        alog.ui_alerte(f"{message}", icon_map.get(type_alerte, "icon_borne_hors_ligne.svg"), resolved=False)

        if _on_alerte_changed:
            _on_alerte_changed()
        # Page rupture uniquement pour les alertes visuellement critiques (rouges)
        if gravite_visuelle == "critique" and _on_alerte_critique:
            _on_alerte_critique(True)

        # 2. ENSUITE envoyer à Supabase — gravité "warning" pour les types
        # qui ne doivent pas déclencher de SMS (drive_*), "critique" sinon.
        gravite_supabase = "warning" if type_alerte in _TYPES_NO_SMS else "critique"
        payload = {
            "borne_id": borne_id,
            "type": type_alerte,
            "source": source,
            "message": message,
            "gravite": gravite_supabase,
            "statut": "ouverte",
            "timestamp": datetime.now().astimezone().isoformat(),
        }
        r = supa.http_post(
            f"{supa.SUPABASE_URL}/rest/v1/alertes",
            headers=supa.HEADERS_MINIMAL,
            json=payload,
            timeout=10,
        )
        if r.status_code not in (200, 201):
            print(f"  [ALERTE] ERREUR Supabase {type_alerte}: {r.status_code}")
        return True
    except Exception as e:
        print(f"  [ALERTE] EXCEPTION création {type_alerte}: {e}")
        return False


def _resoudre_alertes(borne_id, types):
    """Resout une alerte si elle est ouverte en cache OU en base.

    Bug v1.0.24.8 et avant : `if t not in _alertes_ouvertes: continue` skipait
    le PATCH Supabase si le cache local etait desynchronise (= cache vide
    car _charger_cache_alertes avait echoue au boot, ou crash de l'agent
    entre creation et resolution). Resultat : alerte fantome en base meme
    apres que la condition ait disparu - page rupture maintenue.

    Fix : on tente TOUJOURS le PATCH Supabase. Le GET initial est de toute
    facon necessaire pour avoir l'ID. Si rien en base -> on skip silencieusement
    (cas nominal ou il n'y a vraiment rien a resoudre)."""
    for t in types:
        was_in_cache = t in _alertes_ouvertes
        try:
            # 1. Mettre a jour le cache local et l'UI (si l'alerte etait connue)
            if was_in_cache:
                _alertes_ouvertes.discard(t)
                print(f"  [RÉSOLU] {t}")
                import activity_logger as alog
                from alertes.data import TYPE_LABELS, TYPE_TO_ICON
                label = TYPE_LABELS.get(t, t)
                icon = TYPE_TO_ICON.get(t, "icon_borne_hors_ligne.svg")
                alog.log_alerte_resolue(t, "agent-auto")
                alog.ui_alerte(f"{label} — Résolu par Agent", icon, resolved=True)

                if _on_alerte_changed:
                    _on_alerte_changed()
                # Cacher la page rupture s'il ne reste plus d'alertes visuellement critiques
                alertes_critiques_restantes = _alertes_ouvertes - _TYPES_WARNING_VISUEL
                if _on_alerte_critique and not alertes_critiques_restantes:
                    _on_alerte_critique(False)

            # 2. TOUJOURS chercher en base pour rattraper les alertes orphelines
            #    (cache desynchro, alerte creee par un agent precedent, etc.)
            r = supa.http_get(
                f"{supa.SUPABASE_URL}/rest/v1/alertes"
                f"?borne_id=eq.{borne_id}&type=eq.{t}&statut=eq.ouverte&select=id",
                headers=supa.HEADERS, timeout=10,
            )
            if r.status_code == 200 and r.json():
                alerte_id = r.json()[0]["id"]
                supa.http_patch(
                    f"{supa.SUPABASE_URL}/rest/v1/alertes?id=eq.{alerte_id}",
                    headers=supa.HEADERS_MINIMAL,
                    json={
                        "statut": "resolue",
                        "resolue_par": "agent-auto",
                        "resolue_at": datetime.now().astimezone().isoformat(),
                    },
                    timeout=10,
                )
        except Exception as e:
            print(f"  [RÉSOLU] ERREUR {t}: {e}")


KAPSULE_FREEZE_SECONDS = 300          # v1.0.28.24 : 5 min (etait 2 min) — laisse le temps au boot Kapsule
AGENT_LIVE_SECONDS = 180              # seuil "agent lui-meme vivant" (heartbeat agent tourne toutes les 60-90s)


def _parse_ts_safe(raw):
    """Parse un timestamp ISO en datetime UTC tz-aware. Retourne None si illisible."""
    try:
        iso = raw.replace("Z", "+00:00") if isinstance(raw, str) else None
        if not iso:
            return None
        from datetime import timezone as _tz
        dt = datetime.fromisoformat(iso)
        return dt if dt.tzinfo else dt.replace(tzinfo=_tz.utc)
    except Exception:
        return None


def verifier_kapsule_heartbeat(borne_id, nom_lieu):
    """Verifie que Kapsule Bar poste bien ses heartbeats (champs kapsule_*
    sur heartbeats). Totalement isole : ne doit JAMAIS lever d'exception
    vers l'appelant.

    Cas :
    a) kapsule_timestamp NULL           -> borne sans Kapsule : silencieux, aucune alerte
    b) kapsule_timestamp > KAPSULE_FREEZE_SECONDS
       ET agent lui-meme vivant         -> Kapsule fige/arrete : alerte kapsule_fige
    c) kapsule_timestamp recent MAIS
       kapsule_hostname != OS hostname  -> config clonee : alerte kapsule_mauvaise_borne

    v1.0.28.24 — 3 garde-fous contre les fausses alertes qui ont spam SMS
    du 07 au 10/11 (vu sur presque toutes les bornes Kapsule : Bibs, Comptoir,
    Speakeasy, R by royale, Berliner, Barriellt, casa royale, Imaginaire,
    Parc Ohlain) :
      1. Hors horaires d'ouverture -> skip (la borne est eteinte la nuit,
         normal que Kapsule ne poste pas). Oubli de la v1.0.28.23.
      2. Si l'agent LUI-MEME n'a pas pu poster depuis > AGENT_LIVE_SECONDS,
         c'est un probleme reseau (wifi coupe, serveur Supabase down).
         Le kapsule_timestamp est forcement vieux dans ce cas aussi, mais
         Kapsule n'y est pour rien -> skip.
      3. Seuil remonte de 120 s a 300 s (confirme par l'autre Claude cote
         kapsule-bar : le boot Kapsule + Windows peut legitiment depasser
         2 min avant le premier heartbeat, pas un bug).
    """
    try:
        # Garde-fou 1 : hors horaires -> skip (rien n'est cense poster)
        if not _est_dans_horaires(borne_id):
            return

        r = supa.http_get(
            f"{supa.SUPABASE_URL}/rest/v1/heartbeats"
            f"?borne_id=eq.{borne_id}"
            f"&select=timestamp,kapsule_timestamp,kapsule_hostname"
            f"&limit=1",
            headers=supa.HEADERS, timeout=10,
        )
        if r.status_code != 200:
            print(f"  [KAPSULE_CHECK] GET heartbeats status={r.status_code}, skip")
            return
        rows = r.json()
        if not rows:
            return  # aucune ligne heartbeat pour cette borne : silencieux
        row = rows[0]
        kts_raw = row.get("kapsule_timestamp")
        agent_ts_raw = row.get("timestamp")
        khost = row.get("kapsule_hostname")

        # Cas (a) : jamais de heartbeat Kapsule -> borne dslrBooth pure
        if kts_raw is None:
            _resoudre_alertes(borne_id, ["kapsule_fige", "kapsule_mauvaise_borne"])
            return

        kts = _parse_ts_safe(kts_raw)
        agent_ts = _parse_ts_safe(agent_ts_raw)
        if kts is None:
            print(f"  [KAPSULE_CHECK] kapsule_timestamp illisible: {kts_raw!r}, skip")
            return

        from datetime import timezone as _tz
        now_utc = datetime.now(_tz.utc)
        age_kapsule_s = (now_utc - kts).total_seconds()
        age_agent_s = (now_utc - agent_ts).total_seconds() if agent_ts else None

        bar = nom_lieu or "la borne"
        # Cas (b) : Kapsule fige
        if age_kapsule_s > KAPSULE_FREEZE_SECONDS:
            # Garde-fou 2 : si l'agent LUI-MEME n'arrive pas a poster recemment
            # (wifi coupe, Supabase down), on ne peut pas juger Kapsule. Skip.
            if age_agent_s is None or age_agent_s > AGENT_LIVE_SECONDS:
                print(f"  [KAPSULE_CHECK] skip : agent lui-meme vieux "
                      f"(age_agent={age_agent_s}s), probleme reseau pas Kapsule")
                return
            if not _alerte_deja_ouverte(borne_id, "kapsule_fige"):
                _creer_alerte(
                    borne_id, "kapsule_fige", "kapsule_watcher",
                    f"Kapsule Bar fige sur {bar} (dernier heartbeat Kapsule il y a "
                    f"{int(age_kapsule_s // 60)} min).",
                    "warning",
                )
            return

        # Resolution si kapsule_fige etait ouverte et heartbeat redevient recent
        _resoudre_alertes(borne_id, ["kapsule_fige"])

        # Cas (c) : hostname mismatch (seulement si on a un vrai hostname a comparer)
        if khost:
            import socket
            os_host = socket.gethostname()
            if os_host and khost != os_host:
                if not _alerte_deja_ouverte(borne_id, "kapsule_mauvaise_borne"):
                    _creer_alerte(
                        borne_id, "kapsule_mauvaise_borne", "kapsule_watcher",
                        f"Config Kapsule clonee sur {bar} : heartbeat Kapsule "
                        f"depuis '{khost}' alors que cette machine est '{os_host}'.",
                        "warning",
                    )
                return
        _resoudre_alertes(borne_id, ["kapsule_mauvaise_borne"])
    except Exception as e:
        # NE JAMAIS casser la boucle de monitoring pour les autres alertes.
        print(f"  [KAPSULE_CHECK] exception isolee: {e}")


def verifier_alertes(borne_id, nom_lieu, donnees):
    """Vérifie toutes les données collectées et crée/résout les alertes.

    donnees = dict avec les clés du heartbeat :
        imprimante_statut_code, feuilles_restantes, appareil_connecte,
        dslrbooth_running, disque_libre_go, ssid_wifi
    """
    # Check Kapsule heartbeat independamment (isole dans sa propre fonction
    # try/except). Appel ici pour qu'il tourne a la meme frequence que les
    # autres checks (chaque tick heartbeat, env 60-90s).
    verifier_kapsule_heartbeat(borne_id, nom_lieu)
    from monitoring.photo_app import is_kapsule_borne
    kapsule = is_kapsule_borne()

    status = donnees.get("imprimante_statut_code")
    feuilles = donnees.get("feuilles_restantes")
    bar = nom_lieu or "la borne"
    print(f"  [ALERTES] status=0x{status:X}, feuilles={feuilles}" if status else f"  [ALERTES] status=None, feuilles={feuilles}")

    # Si le bar est fermé → aucune alerte (tout est éteint, c'est normal)
    global _papier_rupture_ticks
    if not _est_dans_horaires(borne_id):
        _papier_rupture_ticks = 0
        return

    # ══════════════════════════════════════════════
    # 0. IMPRIMANTE DÉCONNECTÉE
    # ══════════════════════════════════════════════

    global _imprimante_disconnect_ticks
    imprimante_statut = donnees.get("imprimante_statut") or ""
    deconnecte = (
        status == 0x80000000
        or imprimante_statut in ("Imprimante déconnectée", "Imprimante non trouvée", "DLL introuvable")
    )
    # status=None et statut="" ou None : lecture pas encore faite ou DLL en hang.
    # On NE declenche PAS d'alerte dans ce cas (eviterait les fausses alertes).
    # On ne touche PAS au compteur non plus (pas d'info -> on suspend le decompte).
    statut_lisible = status is not None and bool(imprimante_statut)

    if deconnecte:
        _imprimante_disconnect_ticks += 1
        # Une seule lecture deconnectee = transient (DLL busy, conflit avec
        # printer_counter, USB glitch). On exige IMPRIMANTE_DECONNECT_CONFIRMATION_TICKS
        # heartbeats consecutifs pour creer l'alerte (= ~2 minutes de vraie deconnexion).
        if _imprimante_disconnect_ticks >= IMPRIMANTE_DECONNECT_CONFIRMATION_TICKS:
            if not _alerte_deja_ouverte(borne_id, "imprimante_deconnectee"):
                _creer_alerte(borne_id, "imprimante_deconnectee", "imprimante",
                              f"Imprimante déconnectée sur {bar}.", "critique")
        else:
            print(f"  [ALERTES] imprimante deconnectee tick {_imprimante_disconnect_ticks}/{IMPRIMANTE_DECONNECT_CONFIRMATION_TICKS} (transient, pas d'alerte)")
    elif statut_lisible:
        # Statut clairement OK : reset compteur + resout d'eventuelles alertes ouvertes
        _imprimante_disconnect_ticks = 0
        _resoudre_alertes(borne_id, ["imprimante_deconnectee"])

    # ══════════════════════════════════════════════
    # 1. ALERTES IMPRIMANTE (codes DNP)
    # ══════════════════════════════════════════════

    # v1.0.28.30 : toutes les tables de codes ci-dessous (ALERTES_CRITIQUES,
    # ALERTES_WARNING, SEUIL_ERREUR_MECANIQUE, CODES_NORMAUX) ont ete
    # construites et validees sur la DS620. Les appliquer a un modele dont on
    # n'a pas encore observe les codes reels est un pari a sens unique :
    #   - une collision sur un des 7 codes d'ALERTES_CRITIQUES declenche une
    #     alerte critique, un SMS, ET l'ecran de rupture plein ecran qui
    #     bloque la borne pour les clients ;
    #   - une collision sur CODES_NORMAUX resout a tort 9 types d'alertes.
    # Sur la RX1, un seul code a ete observe a ce jour (0x00010001 "En
    # veille", identique a la DS620) : c'est encourageant, pas suffisant.
    # Tant que le modele n'est pas valide, on journalise le code brut sans
    # rien en conclure. C'est ainsi qu'on constituera la table.
    #
    # dll_utilisee None = chemin qui ne renseigne pas la clef (cache
    # heartbeat, ou status deja None) -> comportement d'avant, inchange.
    from .constants import STATUS_CODES_TRUSTED_DLLS
    dll_utilisee = donnees.get("imprimante_dll")
    codes_fiables = dll_utilisee is None or dll_utilisee in STATUS_CODES_TRUSTED_DLLS

    if status and not codes_fiables:
        global _dernier_code_non_interprete
        if status != _dernier_code_non_interprete:
            # Deduplique : sans ca, un code stable ecrirait une ligne par
            # heartbeat (~1 400/jour) et noierait le seul code qui nous
            # interesse vraiment, celui d'une vraie panne.
            _dernier_code_non_interprete = status
            print(f"  [ALERTES] code 0x{status:08X} non interprete ({dll_utilisee}) - aucune conclusion")
            try:
                import activity_logger as alog
                alog.log_generic(
                    "ALERTES",
                    f"code statut 0x{status:08X} observe sur {dll_utilisee} "
                    f"- non interprete (modele pas encore valide)",
                )
            except Exception:
                pass

    elif status and status in ALERTES_CRITIQUES:
        info = ALERTES_CRITIQUES[status]
        if not _alerte_deja_ouverte(borne_id, info["type"]):
            _creer_alerte(borne_id, info["type"], "imprimante",
                          f"{info['message']} ({bar})", "critique")

    elif status and status >= SEUIL_ERREUR_MECANIQUE and status != 0x80000000:
        if not _alerte_deja_ouverte(borne_id, "erreur_mecanique"):
            _creer_alerte(borne_id, "erreur_mecanique", "imprimante",
                          f"Erreur mécanique sur {bar}. SAV nécessaire.", "critique")

    elif status and status in ALERTES_WARNING:
        info = ALERTES_WARNING[status]
        if not _alerte_deja_ouverte(borne_id, info["type"]):
            _creer_alerte(borne_id, info["type"], "imprimante",
                          f"{info['message']} ({bar})", "warning")

    # Statut normal → résoudre les alertes imprimante.
    # Gardé aussi : resoudre une alerte sur la foi d'un code qu'on ne sait pas
    # lire reviendrait a effacer une vraie panne.
    # v1.0.28.34 : sauf "fin_papier" tant qu'il reste <= SEUIL_PAPIER_RUPTURE
    # feuilles. A ce seuil l'imprimante est "En veille" (code normal) :
    # sans cette exception elle resoudrait aussitot l'alerte creee plus bas.
    papier_quasi_vide = feuilles is not None and 0 < feuilles <= SEUIL_PAPIER_RUPTURE
    # 0 inclus pour la NON-resolution : une DS620 endormie lit 0 avec un
    # statut normal ; ce 0 ne doit pas lever une rupture posee au seuil
    # (sinon la borne rouvre, puis rupture + nouveau SMS a chaque reveil).
    garder_fin_papier = feuilles is not None and feuilles <= SEUIL_PAPIER_RUPTURE
    fin_papier_deja_resolue = False
    if status and codes_fiables and status in CODES_NORMAUX:
        a_resoudre = [
            "bourrage_papier", "fin_papier", "fin_ruban", "erreur_ruban",
            "capot_ouvert", "bac_chutes_plein", "erreur_mecanique", "erreur_donnees",
            "surchauffe",
        ]
        if garder_fin_papier:
            a_resoudre.remove("fin_papier")
        else:
            fin_papier_deja_resolue = True
        _resoudre_alertes(borne_id, a_resoudre)

    # ══════════════════════════════════════════════
    # 1b. PAPIER QUASI VIDE (<= SEUIL_PAPIER_RUPTURE feuilles) -> RUPTURE
    # ══════════════════════════════════════════════
    # v1.0.28.34 : demande exploitation. On bloque la borne a SEUIL_PAPIER_RUPTURE (5) feuilles au
    # lieu d'attendre 0 (le statut DNP "Fin de papier" ne tombe qu'une fois
    # le rouleau vide). Meme type que la fin de papier DNP : meme ecran de
    # rupture, meme SMS, meme libelle dashboard.
    # 0 est exclu : une DS620 en veille peut lire 0, ce n'est pas une preuve
    # (un vrai rouleau vide est couvert par le statut 0x10008 ci-dessus).
    # Fonde sur le compteur, pas sur les codes : vaut aussi pour la RX1.
    # Seuls de VRAIS releves comptent pour la confirmation : une lecture
    # rejouee par le heartbeat (DLL lente, port tenu par Kapsule) n'est pas
    # une seconde preuve. Compteur inconnu ou a 0 = on repart de zero.
    # (_papier_rupture_ticks est declare global en tete de la fonction.)
    rejouee = bool(donnees.get("_lecture_rejouee"))
    if papier_quasi_vide and rejouee:
        pass
    elif papier_quasi_vide:
        _papier_rupture_ticks += 1
        if _papier_rupture_ticks >= PAPIER_RUPTURE_CONFIRMATION_TICKS:
            if not _alerte_deja_ouverte(borne_id, "fin_papier"):
                _creer_alerte(borne_id, "fin_papier", "imprimante",
                              f"Plus que {feuilles} feuille(s) sur {bar}. Rouleau à changer.",
                              "critique")
    elif feuilles is None or feuilles <= 0:
        _papier_rupture_ticks = 0
    elif feuilles > SEUIL_PAPIER_RUPTURE:
        _papier_rupture_ticks = 0
        # Rouleau change : on leve la rupture si elle venait du compteur.
        # Si l'imprimante dit encore "Fin de papier" (0x10008), le bloc des
        # codes DNP ci-dessus la recree au meme tick.
        # (Deja fait ci-dessus si le statut etait normal : pas de 2e requete.)
        if not (status == 0x10008 and codes_fiables) and not fin_papier_deja_resolue:
            _resoudre_alertes(borne_id, ["fin_papier"])

    # ══════════════════════════════════════════════
    # 2. PAPIER BAS (< 50 feuilles)
    # ══════════════════════════════════════════════

    if feuilles is not None and 0 < feuilles < SEUIL_PAPIER_BAS:
        if not _alerte_deja_ouverte(borne_id, "papier_bas"):
            _creer_alerte(borne_id, "papier_bas", "imprimante",
                          f"Papier bas sur {bar}. Moins de {SEUIL_PAPIER_BAS} feuilles.", "warning")
    elif feuilles is not None and feuilles >= SEUIL_PAPIER_BAS:
        _resoudre_alertes(borne_id, ["papier_bas"])

    # ══════════════════════════════════════════════
    # 3. CAMÉRA DÉCONNECTÉE
    # ══════════════════════════════════════════════

    global _camera_disconnect_ticks
    appareil = donnees.get("appareil_connecte", False)
    if not appareil:
        _camera_disconnect_ticks += 1
        # Meme garde-fou que imprimante_deconnectee : on exige
        # CAMERA_DECONNECT_CONFIRMATION_TICKS heartbeats consecutifs avant alerte.
        if _camera_disconnect_ticks >= CAMERA_DECONNECT_CONFIRMATION_TICKS:
            if not _alerte_deja_ouverte(borne_id, "camera_deconnectee"):
                _creer_alerte(borne_id, "camera_deconnectee", "camera",
                              f"Caméra déconnectée sur {bar}. Vérifier le câble USB.", "critique")
        else:
            print(f"  [ALERTES] camera deconnectee tick {_camera_disconnect_ticks}/{CAMERA_DECONNECT_CONFIRMATION_TICKS} (transient, pas d'alerte)")
    else:
        _camera_disconnect_ticks = 0
        _resoudre_alertes(borne_id, ["camera_deconnectee"])

    # ══════════════════════════════════════════════
    # 4. CRASH DSLRBOOTH
    # ══════════════════════════════════════════════
    # Sur borne Kapsule, dslrbooth ne tourne jamais → faux positif critique
    # permanent (page rupture + SMS). Le crash de Kapsule est déjà géré par
    # KapsuleWatcher (kapsule_crash/ferme + relance auto, sans SMS).
    if kapsule:
        # Nettoie une alerte crash_dslrbooth legacy éventuelle (creee avant
        # migration) — sinon elle reste collee au dashboard.
        _resoudre_alertes(borne_id, ["crash_dslrbooth"])
    else:
        dslrbooth = donnees.get("dslrbooth_running", False)
        if not dslrbooth:
            if not _alerte_deja_ouverte(borne_id, "crash_dslrbooth"):
                _creer_alerte(borne_id, "crash_dslrbooth", "dslrbooth",
                              f"DSLRBOOTH ne tourne pas sur {bar}.", "critique")
        else:
            _resoudre_alertes(borne_id, ["crash_dslrbooth"])

    # ══════════════════════════════════════════════
    # 5. CRASH CASH INTERFACE
    # ══════════════════════════════════════════════

    cash_running = donnees.get("cash_interface_running", False)
    if not cash_running:
        if not _alerte_deja_ouverte(borne_id, "crash_cashinterface"):
            _creer_alerte(borne_id, "crash_cashinterface", "cashinterface",
                          f"Cash Interface ne tourne pas sur {bar}.", "critique")
    else:
        _resoudre_alertes(borne_id, ["crash_cashinterface"])

    # ══════════════════════════════════════════════
    # 6. DISQUE BAS / PLEIN
    # ══════════════════════════════════════════════

    disque = donnees.get("disque_libre_go")
    if disque is not None:
        if disque < SEUIL_DISQUE_PLEIN:
            if not _alerte_deja_ouverte(borne_id, "disque_plein"):
                _creer_alerte(borne_id, "disque_plein", "système",
                              f"Disque plein sur {bar}. Moins de {SEUIL_DISQUE_PLEIN} Go.", "critique")
        elif disque < SEUIL_DISQUE_BAS:
            _resoudre_alertes(borne_id, ["disque_plein"])
            if not _alerte_deja_ouverte(borne_id, "disque_bas"):
                _creer_alerte(borne_id, "disque_bas", "système",
                              f"Disque bas sur {bar}. Moins de {SEUIL_DISQUE_BAS} Go.", "warning")
        else:
            _resoudre_alertes(borne_id, ["disque_plein", "disque_bas"])

    # ══════════════════════════════════════════════
    # 6. BORNE HORS LIGNE (pas de WiFi)
    # ══════════════════════════════════════════════

    wifi = donnees.get("ssid_wifi")
    if not wifi:
        if not _alerte_deja_ouverte(borne_id, "borne_hors_ligne"):
            _creer_alerte(borne_id, "borne_hors_ligne", "réseau",
                          f"Borne hors ligne sur {bar}. Pas de connexion réseau.", "critique")
    else:
        _resoudre_alertes(borne_id, ["borne_hors_ligne"])

    # ══════════════════════════════════════════════
    # 8. COUPE 2 POUCES — vérifier que le mode est cohérent
    # ══════════════════════════════════════════════

    # Sur borne Kapsule, la coupe est pilotée par Kapsule lui-même (par job)
    # — le flag mode_coupe agent ne reflète plus rien, ce check produirait
    # un faux positif permanent.
    if kapsule:
        # Nettoie une alerte coupe_incoherente legacy éventuelle.
        _resoudre_alertes(borne_id, ["coupe_incoherente"])
    else:
        mode_coupe = donnees.get("mode_coupe")
        if mode_coupe == "Coupe désactivée":
            if not _alerte_deja_ouverte(borne_id, "coupe_incoherente"):
                nom_imp = donnees.get("nom_imprimante") or "imprimante"
                _creer_alerte(borne_id, "coupe_incoherente", "imprimante",
                              f"Coupe 2 pouces désactivée sur {nom_imp} ({bar}).", "warning")
        elif mode_coupe == "Coupe activée":
            _resoudre_alertes(borne_id, ["coupe_incoherente"])
