"""Assistant du matin : récap quotidien construit à partir de l'agenda Google et de la boîte Gmail.

Accès en LECTURE SEULE (gmail.readonly, calendar.readonly) : l'appli ne peut ni envoyer, ni modifier, ni
supprimer quoi que ce soit chez Google. Pas de dépendance à Flask : la base est passée en paramètre et tous
les appels réseau passent par `appel_http` (remplaçable dans les tests, Google n'ayant pas de bac à sable).

Ce qui est conservé en base : le jeton d'actualisation (chiffré) et, pour chaque jour, le récap généré
(expéditeur, objet, début du message, rendez-vous). Jamais le corps complet d'un mail. Effacé après 7 jours.
"""
import email.header
import email.utils
import html
import json
import urllib.parse
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import google_avis
from google_avis import ErreurGoogle, chiffrer, dechiffrer

PARIS = ZoneInfo("Europe/Paris")
SCOPES = (
    "openid email https://www.googleapis.com/auth/gmail.readonly "
    "https://www.googleapis.com/auth/calendar.readonly"
)
URL_AUTORISATION = google_avis.URL_AUTORISATION
URL_JETON = google_avis.URL_JETON
URL_AGENDAS = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
URL_EVENEMENTS = "https://www.googleapis.com/calendar/v3/calendars/{agenda}/events"
URL_MESSAGES = "https://gmail.googleapis.com/gmail/v1/users/me/messages"

HEURE_RECAP = 9            # le récap se prépare à 9 h (Paris)
HEURE_DEBUT_MAILS = 19     # ... avec les mails reçus depuis 19 h la veille
MAX_MAILS = 30
MAX_AUTRES = 100
MAX_AGENDAS = 6
MAX_EVENEMENTS = 40
LONGUEUR_EXTRAIT = 180
CONSERVATION_JOURS = 7
TENTATIVES_MAX = 3
DELAI_ENTRE_TENTATIVES = timedelta(minutes=10)
DELAI_MIN_ACTUALISATION = timedelta(seconds=15)


def appel_http(*args, **kwargs):
    """Point d'entrée réseau unique (les tests le remplacent)."""
    return google_avis.appel_http(*args, **kwargs)


def _appel(methode, url, **kwargs):
    try:
        return appel_http(methode, url, **kwargs)
    except ErreurGoogle as e:
        if e.code == "acces_api":
            raise ErreurGoogle(
                "acces_api",
                "Google refuse l'accès : vérifiez que l'API Gmail et l'API Google Agenda sont activées dans "
                "Google Cloud et que ce compte a bien accepté la lecture de l'agenda et des mails, puis reconnectez-vous.",
            )
        raise


# ---------- OAuth ----------

def est_configure():
    return google_avis.est_configure()


def url_autorisation(redirect_uri, etat):
    client_id, _ = google_avis._identifiants()
    return URL_AUTORISATION + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPES,
        "access_type": "offline", "prompt": "consent", "state": etat,
    })


def echanger_code(code, redirect_uri):
    client_id, secret = google_avis._identifiants()
    return _appel("POST", URL_JETON, formulaire={
        "code": code, "client_id": client_id, "client_secret": secret,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code",
    })


def jeton_acces(refresh_token):
    client_id, secret = google_avis._identifiants()
    return _appel("POST", URL_JETON, formulaire={
        "refresh_token": refresh_token, "client_id": client_id,
        "client_secret": secret, "grant_type": "refresh_token",
    })["access_token"]


def email_du_compte(jeton):
    return _appel("GET", google_avis.URL_PROFIL, jeton=jeton).get("email", "")


def scopes_accordes(reponse_jeton):
    """Google peut accorder moins que demandé (cases décochées) : on vérifie avant de dire « connecté »."""
    accordes = set((reponse_jeton.get("scope") or "").split())
    attendus = {s for s in SCOPES.split() if s.startswith("https://")}
    return attendus <= accordes if accordes else True  # réponse sans scope : on laisse les appels trancher


# ---------- Agenda ----------

def _date_google(valeur):
    """'2026-12-16T10:00:00+01:00' ou '...Z' -> datetime avec fuseau (heure de Paris)."""
    return datetime.fromisoformat(valeur.replace("Z", "+00:00")).astimezone(PARIS)


def agendas_affiches(jeton):
    reponse = _appel("GET", URL_AGENDAS, params={"minAccessRole": "reader", "maxResults": 50}, jeton=jeton)
    retenus = []
    for a in reponse.get("items", []):
        if a.get("id", "").endswith("#holiday@group.v.calendar.google.com"):
            continue  # jours fériés : du bruit dans un récap
        if a.get("primary") or a.get("selected"):
            retenus.append(a)
    retenus.sort(key=lambda a: not a.get("primary"))
    return retenus[:MAX_AGENDAS]


def normaliser_evenement(brut, agenda):
    if brut.get("status") == "cancelled":
        return None
    participants = brut.get("attendees") or []
    if any(p.get("self") and p.get("responseStatus") == "declined" for p in participants):
        return None  # un rendez-vous refusé n'attend personne
    debut, fin = brut.get("start") or {}, brut.get("end") or {}
    toute_la_journee = "date" in debut
    try:
        d = _date_google(debut["dateTime"]) if not toute_la_journee else None
        f = _date_google(fin["dateTime"]) if "dateTime" in fin else None
    except (KeyError, ValueError):
        return None
    return {
        "titre": (brut.get("summary") or "(sans titre)").strip()[:200],
        "toute_la_journee": toute_la_journee,
        "debut": d.isoformat(timespec="minutes") if d else None,
        "fin": f.isoformat(timespec="minutes") if f else None,
        "lieu": (brut.get("location") or "").strip()[:200],
        "calendrier": None if agenda.get("primary") else (agenda.get("summaryOverride") or agenda.get("summary") or ""),
        "nb_participants": len([p for p in participants if not p.get("resource")]),
        "visio": bool(brut.get("hangoutLink") or brut.get("conferenceData")),
        "lien": brut.get("htmlLink") or "",
    }


def evenements_du_jour(jeton, jour):
    debut = datetime.combine(jour, time(0, 0), PARIS)
    fin = datetime.combine(jour + timedelta(days=1), time(0, 0), PARIS)
    resultat = []
    for agenda in agendas_affiches(jeton):
        url = URL_EVENEMENTS.format(agenda=urllib.parse.quote(agenda["id"], safe=""))
        reponse = _appel("GET", url, params={
            "timeMin": debut.isoformat(), "timeMax": fin.isoformat(), "singleEvents": "true",
            "orderBy": "startTime", "maxResults": MAX_EVENEMENTS, "timeZone": "Europe/Paris",
        }, jeton=jeton)
        for brut in reponse.get("items", []):
            ev = normaliser_evenement(brut, agenda)
            if ev:
                resultat.append(ev)
    resultat.sort(key=lambda e: (not e["toute_la_journee"], e["debut"] or ""))
    return resultat


# ---------- Mails ----------

def _decoder_entete(valeur):
    try:
        return str(email.header.make_header(email.header.decode_header(valeur or "")))
    except Exception:
        return valeur or ""


def normaliser_mail(brut):
    entetes = {h["name"].lower(): h["value"] for h in (brut.get("payload") or {}).get("headers", [])}
    nom, adresse = email.utils.parseaddr(_decoder_entete(entetes.get("from", "")))
    etiquettes = brut.get("labelIds") or []
    recu = datetime.fromtimestamp(int(brut.get("internalDate", "0")) / 1000, PARIS)
    thread = brut.get("threadId") or brut.get("id")
    return {
        "id": brut["id"],
        "expediteur": (nom or adresse or "Expéditeur inconnu")[:80],
        "adresse": adresse[:120],
        "objet": (_decoder_entete(entetes.get("subject", "")).strip() or "(sans objet)")[:200],
        "extrait": html.unescape(brut.get("snippet", "")).strip()[:LONGUEUR_EXTRAIT],
        "recu_le": recu.isoformat(timespec="minutes"),
        "non_lu": "UNREAD" in etiquettes,
        "important": "IMPORTANT" in etiquettes,
        "leboncoin": adresse.lower().endswith("leboncoin.fr"),
        "lien": f"https://mail.google.com/mail/u/0/#inbox/{thread}",
    }


def mails_recus(jeton, debut, fin):
    """Mails de la boîte de réception reçus entre `debut` et `fin` (datetimes avec fuseau). Les
    promotions et réseaux sociaux ne sont pas détaillés : seulement comptés."""
    base = f"in:inbox after:{int(debut.timestamp())} before:{int(fin.timestamp())}"
    liste = _appel("GET", URL_MESSAGES, params={
        "q": base + " -category:promotions -category:social", "maxResults": MAX_MAILS,
    }, jeton=jeton)
    ids = [m["id"] for m in liste.get("messages", [])]
    autres = _appel("GET", URL_MESSAGES, params={
        "q": base + " (category:promotions OR category:social)", "maxResults": MAX_AUTRES,
    }, jeton=jeton)
    mails = []
    for identifiant in ids:
        brut = _appel(
            "GET", f"{URL_MESSAGES}/{urllib.parse.quote(identifiant, safe='')}"
            "?format=metadata&metadataHeaders=From&metadataHeaders=Subject", jeton=jeton,
        )
        mails.append(normaliser_mail(brut))
    # Les importants et les non lus d'abord ; à égalité, le plus récent d'abord (tri stable en deux passes).
    mails.sort(key=lambda m: m["recu_le"], reverse=True)
    mails.sort(key=lambda m: (not m["important"], not m["non_lu"]))
    return {
        "liste": mails,
        "plus": bool(liste.get("nextPageToken")),
        "autres": len(autres.get("messages", [])),
        "autres_plus": bool(autres.get("nextPageToken")),
    }


# ---------- Récap ----------

def fenetre_mails(maintenant):
    """De 19 h la veille jusqu'à maintenant (le récap de 9 h couvre donc 19 h → 9 h)."""
    debut = datetime.combine(maintenant.date() - timedelta(days=1), time(HEURE_DEBUT_MAILS, 0), PARIS)
    return debut, maintenant


def construire_recap(jeton, maintenant):
    """Récap du jour. Agenda et mails échouent séparément (une API en panne ne vide pas l'autre) ;
    une autorisation à refaire, elle, remonte aussitôt."""
    maintenant = maintenant.astimezone(PARIS)
    debut, fin = fenetre_mails(maintenant)
    recap = {
        "jour": maintenant.date().isoformat(), "genere_le": maintenant.isoformat(timespec="minutes"),
        "periode_mails": {"debut": debut.isoformat(timespec="minutes"), "fin": fin.isoformat(timespec="minutes")},
        "agenda": None, "mails": None, "erreurs": {},
    }
    for cle, fonction in (
        ("agenda", lambda: evenements_du_jour(jeton, maintenant.date())),
        ("mails", lambda: mails_recus(jeton, debut, fin)),
    ):
        try:
            recap[cle] = fonction()
        except ErreurGoogle as e:
            if e.code == "reconnexion":
                raise
            recap["erreurs"][cle] = e.message
    return recap


# ---------- Base de données ----------

def _utc():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def enregistrer_connexion(db, cle_secrete, utilisateur_id, refresh_token, email_compte):
    db.execute(
        """INSERT INTO assistant_connexions (utilisateur_id, email, refresh_token, connecte_le, actif)
           VALUES (?, ?, ?, ?, 1)
           ON CONFLICT(utilisateur_id) DO UPDATE SET email = excluded.email, refresh_token = excluded.refresh_token,
             connecte_le = excluded.connecte_le, derniere_erreur = NULL, actif = 1""",
        (utilisateur_id, email_compte, chiffrer(cle_secrete, refresh_token), _utc()),
    )
    db.commit()


def connexion(db, utilisateur_id):
    return db.execute("SELECT * FROM assistant_connexions WHERE utilisateur_id = ?", (utilisateur_id,)).fetchone()


def supprimer_connexion(db, cle_secrete, utilisateur_id):
    """Révoque l'autorisation chez Google (si possible) puis efface jeton et récaps."""
    ligne = connexion(db, utilisateur_id)
    if ligne is None:
        return
    try:
        google_avis.revoquer(dechiffrer(cle_secrete, ligne["refresh_token"]))
    except ErreurGoogle:
        pass
    db.execute("DELETE FROM assistant_connexions WHERE utilisateur_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM recaps_assistant WHERE utilisateur_id = ?", (utilisateur_id,))
    db.commit()


def recap_enregistre(db, utilisateur_id, jour):
    ligne = db.execute(
        "SELECT * FROM recaps_assistant WHERE utilisateur_id = ? AND jour = ?", (utilisateur_id, str(jour))
    ).fetchone()
    if ligne is None:
        return None
    return {
        "contenu": json.loads(ligne["contenu"]) if ligne["contenu"] else None,
        "erreur": ligne["erreur"], "tentatives": ligne["tentatives"],
    }


def _jeton_pour(db, cle_secrete, utilisateur_id):
    ligne = connexion(db, utilisateur_id)
    return jeton_acces(dechiffrer(cle_secrete, ligne["refresh_token"]))


def _noter_erreur(db, utilisateur_id, jour, e):
    db.execute(
        "UPDATE recaps_assistant SET erreur = ? WHERE utilisateur_id = ? AND jour = ?", (e.message, utilisateur_id, str(jour))
    )
    if e.code == "reconnexion":
        db.execute("UPDATE assistant_connexions SET derniere_erreur = ? WHERE utilisateur_id = ?", (e.message, utilisateur_id))
    db.commit()


def _enregistrer_recap(db, utilisateur_id, jour, recap):
    db.execute(
        "UPDATE recaps_assistant SET contenu = ?, genere_le = ?, erreur = NULL WHERE utilisateur_id = ? AND jour = ?",
        (json.dumps(recap, ensure_ascii=False), _utc(), utilisateur_id, str(jour)),
    )
    db.execute("UPDATE assistant_connexions SET derniere_erreur = NULL WHERE utilisateur_id = ?", (utilisateur_id,))
    db.commit()


def _reserver(db, utilisateur_id, jour, maintenant):
    """Réserve la génération du jour : un seul worker (ou un seul clic) la lance à la fois.
    Retourne True si la place est à nous."""
    maintenant_txt = maintenant.astimezone(PARIS).strftime("%Y-%m-%d %H:%M:%S")
    cur = db.execute(
        """INSERT OR IGNORE INTO recaps_assistant (utilisateur_id, jour, tentatives, derniere_tentative)
           VALUES (?, ?, 1, ?)""", (utilisateur_id, str(jour), maintenant_txt),
    )
    db.commit()
    return cur.rowcount == 1


def _reprendre(db, ligne, maintenant):
    """Une génération déjà amorcée (échec ou worker disparu) : on la reprend si l'ancienne tentative est
    assez ancienne, avec un verrou optimiste sur la date de dernière tentative."""
    maintenant_txt = maintenant.astimezone(PARIS).strftime("%Y-%m-%d %H:%M:%S")
    cur = db.execute(
        """UPDATE recaps_assistant SET tentatives = tentatives + 1, derniere_tentative = ?
           WHERE utilisateur_id = ? AND jour = ? AND contenu IS NULL AND derniere_tentative IS ?""",
        (maintenant_txt, ligne["utilisateur_id"], ligne["jour"], ligne["derniere_tentative"]),
    )
    db.commit()
    return cur.rowcount == 1


def generer_recaps_du_matin(db, cle_secrete, maintenant, notifier=None):
    """Appelée chaque minute par chaque worker. À partir de 9 h (Paris), prépare le récap du jour de
    chaque compte connecté qui n'en a pas encore. `notifier(utilisateur_id, recap)` envoie la
    notification. Retourne le nombre de récaps générés."""
    maintenant = maintenant.astimezone(PARIS)
    if maintenant.hour < HEURE_RECAP:
        return 0
    jour = maintenant.date()
    generes = 0
    for conn in db.execute("SELECT utilisateur_id FROM assistant_connexions WHERE actif = 1").fetchall():
        uid = conn["utilisateur_id"]
        ligne = db.execute("SELECT * FROM recaps_assistant WHERE utilisateur_id = ? AND jour = ?", (uid, str(jour))).fetchone()
        if ligne is None:
            if not _reserver(db, uid, jour, maintenant):
                continue
        else:
            if ligne["contenu"] is not None or ligne["tentatives"] >= TENTATIVES_MAX:
                continue
            derniere = datetime.strptime(ligne["derniere_tentative"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=PARIS) if ligne["derniere_tentative"] else None
            if derniere and maintenant - derniere < DELAI_ENTRE_TENTATIVES:
                continue
            if not _reprendre(db, ligne, maintenant):
                continue
        try:
            recap = construire_recap(_jeton_pour(db, cle_secrete, uid), maintenant)
        except ErreurGoogle as e:
            _noter_erreur(db, uid, jour, e)
            continue
        _enregistrer_recap(db, uid, jour, recap)
        generes += 1
        if notifier:
            try:
                notifier(uid, recap)
            except Exception:
                pass  # la notification n'est jamais bloquante : le récap est déjà prêt dans l'appli
    return generes


def actualiser(db, cle_secrete, utilisateur_id, maintenant):
    """Régénération à la demande (bouton « Actualiser »). Lève ErreurGoogle en cas d'échec ;
    code « trop_tot » si la dernière demande date de moins de 15 secondes."""
    maintenant = maintenant.astimezone(PARIS)
    jour = maintenant.date()
    ligne = db.execute(
        "SELECT * FROM recaps_assistant WHERE utilisateur_id = ? AND jour = ?", (utilisateur_id, str(jour))
    ).fetchone()
    maintenant_txt = maintenant.strftime("%Y-%m-%d %H:%M:%S")
    if ligne is None:
        _reserver(db, utilisateur_id, jour, maintenant)
    else:
        derniere = datetime.strptime(ligne["derniere_tentative"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=PARIS) if ligne["derniere_tentative"] else None
        if derniere and maintenant - derniere < DELAI_MIN_ACTUALISATION:
            raise ErreurGoogle("trop_tot", "Patientez quelques secondes avant d'actualiser à nouveau.")
        db.execute(
            "UPDATE recaps_assistant SET derniere_tentative = ? WHERE utilisateur_id = ? AND jour = ?",
            (maintenant_txt, utilisateur_id, str(jour)),
        )
        db.commit()
    try:
        recap = construire_recap(_jeton_pour(db, cle_secrete, utilisateur_id), maintenant)
    except ErreurGoogle as e:
        _noter_erreur(db, utilisateur_id, jour, e)
        raise
    _enregistrer_recap(db, utilisateur_id, jour, recap)
    return recap


def purger(db, maintenant):
    limite = (maintenant.astimezone(PARIS).date() - timedelta(days=CONSERVATION_JOURS)).isoformat()
    db.execute("DELETE FROM recaps_assistant WHERE jour < ?", (limite,))
    db.commit()
