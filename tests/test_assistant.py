import os, sys, tempfile, sqlite3, json, base64
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs
DATA = tempfile.mkdtemp(prefix="hse_assistant_")
os.environ["DATA_DIR"] = DATA
os.environ["GOOGLE_CLIENT_ID"] = "client-test"
os.environ["GOOGLE_CLIENT_SECRET"] = "secret-test"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server, assistant_google as ag, google_avis
from werkzeug.security import generate_password_hash as h
PARIS = ag.PARIS
app = server.app
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond:
        echecs.append(nom); print("ECHEC", nom, detail)

# ---------- faux Google ----------
APPELS = []
ETAT = {"agenda_en_panne": False, "jeton_revoque": False, "scope": ag.SCOPES, "refresh": "RT-secret-ultra-1"}
def b64(txt): return "=?UTF-8?B?" + base64.b64encode(txt.encode()).decode() + "?="
def evenement(titre, debut, fin, **extra):
    base = {"summary": titre, "start": {"dateTime": debut}, "end": {"dateTime": fin}, "htmlLink": "https://calendar.example/e", "status": "confirmed"}
    base.update(extra); return base
MAILS = {
    "m1": {"id": "m1", "threadId": "t1", "internalDate": str(int(datetime(2026, 12, 15, 21, 14, tzinfo=PARIS).timestamp() * 1000)), "labelIds": ["INBOX", "UNREAD"],
           "snippet": "Bonjour, est-ce que la Clio est toujours dispo ? C&#39;est urgent", "payload": {"headers": [{"name": "From", "value": "Leboncoin <noreply@leboncoin.fr>"}, {"name": "Subject", "value": "Nouveau message de Paul"}]}},
    "m2": {"id": "m2", "threadId": "t2", "internalDate": str(int(datetime(2026, 12, 16, 7, 30, tzinfo=PARIS).timestamp() * 1000)), "labelIds": ["INBOX", "UNREAD", "IMPORTANT"],
           "snippet": "Merci de régler la facture", "payload": {"headers": [{"name": "From", "value": f"{b64('Société Générale')} <banque@sg.example>"}, {"name": "Subject", "value": b64("Facture à régler é")}]}},
    "m3": {"id": "m3", "threadId": "t3", "internalDate": str(int(datetime(2026, 12, 16, 6, 0, tzinfo=PARIS).timestamp() * 1000)), "labelIds": ["INBOX"],
           "snippet": "Déjà lu", "payload": {"headers": [{"name": "From", "value": "collegue@example.test"}, {"name": "Subject", "value": ""}]}},
}
def faux_google(methode, url, params=None, formulaire=None, jeton=None):
    APPELS.append({"m": methode, "u": url, "p": dict(params or {}), "f": dict(formulaire or {}), "jeton": jeton})
    if url == ag.URL_JETON:
        if formulaire.get("grant_type") == "authorization_code":
            r = {"access_token": "AT-1", "scope": ETAT["scope"]}
            if ETAT["refresh"]: r["refresh_token"] = ETAT["refresh"]
            return r
        if ETAT.get("invalid_grant"):
            raise google_avis.ErreurGoogle("reconnexion", "Autorisation expirée ou révoquée : reconnectez le compte Google.")
        return {"access_token": "AT-frais"}
    if url == google_avis.URL_PROFIL: return {"email": "moi@example.test"}
    if url == google_avis.URL_REVOCATION: ETAT["jeton_revoque"] = True; return {}
    if url == ag.URL_AGENDAS:
        return {"items": [
            {"id": "moi@example.test", "summary": "moi@example.test", "primary": True, "selected": True},
            {"id": "nantes@example.test", "summary": "NANTES NORD", "selected": True},
            {"id": "fr.french#holiday@group.v.calendar.google.com", "summary": "Jours fériés", "selected": True},
            {"id": "masque@example.test", "summary": "Masqué", "selected": False},
        ]}
    if "/calendars/" in url and url.endswith("/events"):
        if ETAT["agenda_en_panne"]: raise google_avis.ErreurGoogle("acces_api", "Accès refusé")
        if "moi%40example.test" in url:
            return {"items": [
                evenement("RDV banque", "2026-12-16T14:00:00+01:00", "2026-12-16T15:00:00+01:00", location="Nantes", attendees=[{"email": "a"}, {"email": "b"}], hangoutLink="https://meet.example"),
                {"summary": "Anniversaire équipe", "start": {"date": "2026-12-16"}, "end": {"date": "2026-12-17"}, "htmlLink": "x"},
                evenement("Refusé", "2026-12-16T10:00:00+01:00", "2026-12-16T11:00:00+01:00", attendees=[{"self": True, "responseStatus": "declined"}]),
                evenement("Annulé", "2026-12-16T12:00:00+01:00", "2026-12-16T13:00:00+01:00", status="cancelled"),
                {"start": {"dateTime": "2026-12-16T09:30:00+01:00"}, "end": {"dateTime": "2026-12-16T10:00:00+01:00"}},
            ]}
        return {"items": [evenement("Point agence", "2026-12-16T08:00:00Z", "2026-12-16T08:30:00Z")]}
    if url == ag.URL_MESSAGES:
        q = params["q"]
        if "(category:promotions OR category:social)" in q: return {"messages": [{"id": "p1"}, {"id": "p2"}]}
        return {"messages": [{"id": "m1"}, {"id": "m3"}, {"id": "m2"}]}
    if url.startswith(ag.URL_MESSAGES + "/"):
        return MAILS[url.split("/messages/")[1].split("?")[0]]
    raise AssertionError("appel inattendu : " + url)
ag.appel_http = faux_google
google_avis.appel_http = faux_google

with app.app_context():
    server.init_db(); db = server.get_db()
    c1 = db.execute("select id from commerciaux where actif=1 order by id").fetchone()["id"]
    for ident, role, cid in (("t_admin", "admin", None), ("t_sec", "admin_secondaire", None), ("t_com", "commercial", c1), ("t_anim", "animateur", None)):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id,nom) values (?,?,?,?,?)", (ident, h("x-test-1234", method="pbkdf2:sha256"), role, cid, ident))
    db.commit()
def sql(requete, *p):
    c = sqlite3.connect(server.DB_PATH); c.row_factory = sqlite3.Row
    r = [dict(x) for x in c.execute(requete, p)]; c.close(); return r
def conn():
    c = sqlite3.connect(server.DB_PATH); c.row_factory = sqlite3.Row; return c
def cli(ident):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": "x-test-1234"}); assert r.status_code == 200; return c
anon = app.test_client(); adm, sec, com, anim = cli("t_admin"), cli("t_sec"), cli("t_com"), cli("t_anim")
uid = sql("select id from utilisateurs where identifiant='t_admin'")[0]["id"]
CLE = app.secret_key
def maintenant(j=16, h_=9, mi=0, mois=12, an=2026): return datetime(an, mois, j, h_, mi, tzinfo=PARIS)

# ---------- autorisation demandée ----------
url = ag.url_autorisation("https://x.example/cb", "ETAT1"); q = parse_qs(urlparse(url).query)
scopes = q["scope"][0].split()
v("les autorisations demandées sont en lecture seule (agenda + mails)", set(scopes) == {"openid", "email", "https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/calendar.readonly"}, scopes)
v("aucune autorisation d'écriture n'est demandée", not any(x in " ".join(scopes) for x in ("modify", "send", "compose", "full", "mail.google.com", "calendar.events", "auth/calendar ")))
v("accès hors connexion + state transmis", q["access_type"] == ["offline"] and q["state"] == ["ETAT1"] and q["client_id"] == ["client-test"])

# ---------- fenêtres horaires (heure d'été / d'hiver) ----------
d, f = ag.fenetre_mails(maintenant(16, 9))
v("hiver : de 19h00 la veille à 9h00", d == datetime(2026, 12, 15, 19, 0, tzinfo=PARIS) and d.astimezone(timezone.utc).hour == 18)
d, f = ag.fenetre_mails(maintenant(29, 9, mois=3, an=2027))
v("passage à l'heure d'été (nuit du 28 mars 2027) : 19h00 la veille = 17h00 UTC", d.astimezone(timezone.utc) == datetime(2027, 3, 28, 17, 0, tzinfo=timezone.utc), d)
d, f = ag.fenetre_mails(maintenant(26, 9, mois=10, an=2026))
v("passage à l'heure d'hiver (nuit du 25 octobre 2026) : 19h00 la veille = 18h00 UTC", d.astimezone(timezone.utc) == datetime(2026, 10, 25, 18, 0, tzinfo=timezone.utc), d)

# ---------- agenda et mails normalisés ----------
APPELS.clear()
ev = ag.evenements_du_jour("AT-x", maintenant().date())
titres = [e["titre"] for e in ev]
v("agenda : le rendez-vous refusé, l'annulé, les jours fériés et les agendas masqués sont exclus", "Refusé" not in titres and "Annulé" not in titres and not any("Jours fériés" in str(a["u"]) for a in APPELS) and not any("masque" in a["u"] for a in APPELS), titres)
v("agenda : l'événement « toute la journée » passe en premier", ev[0]["toute_la_journee"] and ev[0]["titre"] == "Anniversaire équipe")
v("agenda : l'ordre est chronologique, un événement sans titre est nommé", [e["titre"] for e in ev[1:]] == ["Point agence", "(sans titre)", "RDV banque"], titres)
v("agenda : les heures sont converties en heure de Paris", [e for e in ev if e["titre"] == "Point agence"][0]["debut"] == "2026-12-16T09:00+01:00")
rdv = [e for e in ev if e["titre"] == "RDV banque"][0]
v("agenda : lieu, participants, visio, lien", rdv["lieu"] == "Nantes" and rdv["nb_participants"] == 2 and rdv["visio"] and rdv["lien"].startswith("https://"))
v("agenda : le nom de l'agenda n'apparaît que pour les agendas partagés", rdv["calendrier"] is None and [e for e in ev if e["titre"] == "Point agence"][0]["calendrier"] == "NANTES NORD")
req_ev = [a for a in APPELS if a["u"].endswith("/events")][0]["p"]
v("agenda : la requête couvre exactement la journée (heure de Paris)", req_ev["timeMin"] == "2026-12-16T00:00:00+01:00" and req_ev["timeMax"] == "2026-12-17T00:00:00+01:00", req_ev)

APPELS.clear()
d, f = ag.fenetre_mails(maintenant())
res = ag.mails_recus("AT-x", d, f)
liste = res["liste"]
v("mails : la requête borne la période (après 19h, avant maintenant) et la boîte de réception", any(f"after:{int(d.timestamp())}" in a["p"].get("q", "") and f"before:{int(f.timestamp())}" in a["p"].get("q", "") and "in:inbox" in a["p"]["q"] for a in APPELS))
v("mails : les promotions sont comptées mais pas détaillées", res["autres"] == 2 and len(liste) == 3)
v("mails : important puis non lu en premier, ensuite par date", [m["id"] for m in liste] == ["m2", "m1", "m3"], [m["id"] for m in liste])
m2 = liste[0]
v("mails : expéditeur et objet encodés (RFC 2047) sont décodés", m2["expediteur"] == "Société Générale" and m2["objet"] == "Facture à régler é", m2)
m1 = liste[1]
v("mails : les entités HTML de l'extrait sont décodées et Leboncoin est repéré", "C'est urgent" in m1["extrait"] and m1["leboncoin"] and not m2["leboncoin"])
v("mails : un objet vide est nommé, le lien ouvre le bon fil dans Gmail", liste[2]["objet"] == "(sans objet)" and m1["lien"] == "https://mail.google.com/mail/u/0/#inbox/t1")
v("mails : seules les métadonnées sont demandées (jamais le corps du message)", all("format=metadata" in a["u"] for a in APPELS if a["u"].startswith(ag.URL_MESSAGES + "/")))

# ---------- connexion (routes) ----------
rep_non = anon.get("/api/assistant")
v("anonyme : 401 partout", rep_non.status_code == 401 and anon.get("/api/assistant/connecter").status_code == 401 and anon.post("/api/assistant/actualiser").status_code == 401 and anon.delete("/api/assistant/connexion").status_code == 401)
for nom, c in (("admin secondaire", sec), ("commercial", com), ("animateur", anim)):
    v(f"{nom} : 403 partout", all(r.status_code == 403 for r in (c.get("/api/assistant"), c.get("/api/assistant/connecter"), c.get("/api/assistant/callback"), c.post("/api/assistant/actualiser"), c.delete("/api/assistant/connexion"))))
j = adm.get("/api/assistant").get_json()
v("avant connexion : configuré, rien de connecté, pas de récap", j["configure"] is True and j["connexion"] is None and j["recap"] is None and j["heure_recap"] == 9 and j["adresse_retour"].endswith("/api/assistant/callback"))
v("actualiser sans compte connecté : 400", adm.post("/api/assistant/actualiser").status_code == 400)
r = adm.get("/api/assistant/connecter")
loc = urlparse(r.headers["Location"]); qs = parse_qs(loc.query)
v("« Connecter » renvoie vers Google avec state et adresse de retour", r.status_code == 302 and loc.netloc == "accounts.google.com" and qs["redirect_uri"][0].endswith("/api/assistant/callback") and len(qs["state"][0]) > 20)
etat1 = qs["state"][0]
r = adm.get("/api/assistant/callback?code=abc&state=faux")
v("retour avec un mauvais state : refusé, rien d'enregistré", "assistant=erreur" in r.headers["Location"] and sql("select count(*) n from assistant_connexions")[0]["n"] == 0)
r = adm.get("/api/assistant/callback?code=abc&state=" + etat1)
v("retour sans nouvelle demande (state déjà consommé) : refusé", "assistant=erreur" in r.headers["Location"])
adm.get("/api/assistant/connecter"); st = parse_qs(urlparse(adm.get("/api/assistant/connecter").headers["Location"]).query)["state"][0]
r = adm.get(f"/api/assistant/callback?error=access_denied&state={st}")
v("autorisation refusée côté Google : message clair, rien d'enregistré", "assistant=erreur" in r.headers["Location"] and sql("select count(*) n from assistant_connexions")[0]["n"] == 0)
st = parse_qs(urlparse(adm.get("/api/assistant/connecter").headers["Location"]).query)["state"][0]
ETAT["scope"] = "openid email https://www.googleapis.com/auth/calendar.readonly"
r = adm.get(f"/api/assistant/callback?code=abc&state={st}")
v("case « mails » décochée chez Google : refusé avec explication", "assistant=erreur" in r.headers["Location"] and "mails" in r.headers["Location"].replace("%20", " ") and sql("select count(*) n from assistant_connexions")[0]["n"] == 0, r.headers["Location"])
ETAT["scope"] = ag.SCOPES; ETAT["refresh"] = None
st = parse_qs(urlparse(adm.get("/api/assistant/connecter").headers["Location"]).query)["state"][0]
r = adm.get(f"/api/assistant/callback?code=abc&state={st}")
v("Google ne fournit pas de jeton permanent : refusé", "assistant=erreur" in r.headers["Location"] and sql("select count(*) n from assistant_connexions")[0]["n"] == 0)
ETAT["refresh"] = "RT-secret-ultra-1"
st = parse_qs(urlparse(adm.get("/api/assistant/connecter").headers["Location"]).query)["state"][0]
r = adm.get(f"/api/assistant/callback?code=abc&state={st}")
v("connexion réussie : retour OK vers l'assistant", r.status_code == 302 and "vue=assistant" in r.headers["Location"] and "assistant=ok" in r.headers["Location"])
ligne = sql("select * from assistant_connexions")[0]
v("le compte est enregistré avec son adresse", ligne["utilisateur_id"] == uid and ligne["email"] == "moi@example.test" and ligne["actif"] == 1)
v("le jeton permanent est chiffré en base (jamais en clair)", "RT-secret-ultra-1" not in ligne["refresh_token"] and ag.dechiffrer(CLE, ligne["refresh_token"]) == "RT-secret-ultra-1")
v("la connexion est inscrite au journal (sans jeton)", any("connecté son compte Google" in x["libelle"] and "RT-secret" not in json.dumps(x) for x in sql("select * from journal_activite where categorie='securite'")))
j = adm.get("/api/assistant").get_json()
v("après connexion : l'état montre le compte", j["connexion"]["email"] == "moi@example.test" and j["recap"] is None)

# ---------- génération à 9 h ----------
envoyes = []
def notifier(u, recap): envoyes.append((u, recap))
db = conn()
v("avant 9h00 : rien n'est préparé", ag.generer_recaps_du_matin(db, CLE, maintenant(16, 8, 59), notifier) == 0 and envoyes == [])
APPELS.clear()
v("à 9h00 : le récap est préparé", ag.generer_recaps_du_matin(db, CLE, maintenant(16, 9, 0), notifier) == 1)
rec = ag.recap_enregistre(db, uid, "2026-12-16")
v("le récap contient l'agenda et les mails", rec["contenu"] is not None and len(rec["contenu"]["agenda"]) == 4 and len(rec["contenu"]["mails"]["liste"]) == 3 and rec["contenu"]["erreurs"] == {})
v("la notification part une fois", len(envoyes) == 1 and envoyes[0][0] == uid)
v("le jeton d'accès vient d'un renouvellement (le jeton permanent n'est jamais envoyé à Gmail/Agenda)", all(a["jeton"] in ("AT-frais", None) for a in APPELS) and not any("RT-secret" in json.dumps(a["p"]) or "RT-secret" in a["u"] for a in APPELS))
v("aucune écriture chez Google : que des lectures (hors échange de jeton)", all(a["m"] == "GET" or a["u"] == ag.URL_JETON for a in APPELS), [a for a in APPELS if a["m"] != "GET" and a["u"] != ag.URL_JETON])
nb_appels = len(APPELS)
v("une minute plus tard (autre worker ou autre passage) : pas de doublon, pas de nouvel appel Google", ag.generer_recaps_du_matin(db, CLE, maintenant(16, 9, 1), notifier) == 0 and len(envoyes) == 1 and len(APPELS) == nb_appels)
v("le lendemain 9h : un nouveau récap", ag.generer_recaps_du_matin(db, CLE, maintenant(17, 9, 0), notifier) == 1 and len(envoyes) == 2)
v("un serveur redémarré à 11h : rattrape le récap manquant du jour", sql("select count(*) n from recaps_assistant where jour='2026-12-17'")[0]["n"] == 1)
ag.generer_recaps_du_matin(db, CLE, maintenant(18, 11, 0), notifier)
v("... même passé 9h00", len(envoyes) == 3 and ag.recap_enregistre(db, uid, "2026-12-18")["contenu"] is not None)

# deux workers qui se disputent la même place
db.execute("delete from recaps_assistant"); db.commit()
a, b = ag._reserver(db, uid, "2026-12-20", maintenant(20, 9)), ag._reserver(db, uid, "2026-12-20", maintenant(20, 9))
v("deux workers simultanés : un seul obtient la place", [a, b].count(True) == 1)

# ---------- pannes ----------
db.execute("delete from recaps_assistant"); db.commit(); envoyes.clear()
ETAT["agenda_en_panne"] = True
ag.generer_recaps_du_matin(db, CLE, maintenant(21, 9), notifier)
rec = ag.recap_enregistre(db, uid, "2026-12-21")
v("agenda en panne : les mails sont quand même livrés, l'erreur est indiquée", rec["contenu"]["agenda"] is None and "Google refuse" in rec["contenu"]["erreurs"]["agenda"] and len(rec["contenu"]["mails"]["liste"]) == 3)
v("... et la notification part avec le total des mails seulement", len(envoyes) == 1)
ETAT["agenda_en_panne"] = False

ETAT["invalid_grant"] = True; db.execute("delete from recaps_assistant"); db.commit(); envoyes.clear()
v("autorisation révoquée chez Google : aucun récap, aucune notification", ag.generer_recaps_du_matin(db, CLE, maintenant(22, 9), notifier) == 0 and envoyes == [])
rec = ag.recap_enregistre(db, uid, "2026-12-22")
v("... l'erreur est mémorisée sur le récap et sur la connexion", rec["contenu"] is None and "reconnectez" in rec["erreur"] and "reconnectez" in ag.connexion(db, uid)["derniere_erreur"])
APPELS.clear()
ag.generer_recaps_du_matin(db, CLE, maintenant(22, 9, 5), notifier)
v("nouvelle tentative trop tôt (5 min) : pas de nouvel essai", not any(a["u"] == ag.URL_JETON for a in APPELS))
ag.generer_recaps_du_matin(db, CLE, maintenant(22, 9, 11), notifier)
v("après 10 min : nouvel essai", ag.recap_enregistre(db, uid, "2026-12-22")["tentatives"] == 2)
ag.generer_recaps_du_matin(db, CLE, maintenant(22, 9, 22), notifier)
ag.generer_recaps_du_matin(db, CLE, maintenant(22, 9, 40), notifier)
v("après 3 tentatives : on abandonne pour la journée (pas d'acharnement)", ag.recap_enregistre(db, uid, "2026-12-22")["tentatives"] == 3)
ETAT["invalid_grant"] = False

# ---------- actualisation à la demande ----------
db.execute("delete from recaps_assistant"); db.commit(); envoyes.clear()
recap = ag.actualiser(db, CLE, uid, maintenant(23, 14, 0))
v("actualiser : récap complet, sans notification", len(recap["mails"]["liste"]) == 3 and envoyes == [])
try:
    ag.actualiser(db, CLE, uid, maintenant(23, 14, 0) + timedelta(seconds=5)); leve = None
except google_avis.ErreurGoogle as e:
    leve = e.code
v("deux clics en moins de 15 s : refusé (trop_tot)", leve == "trop_tot")
v("après 15 s : accepté", len(ag.actualiser(db, CLE, uid, maintenant(23, 14, 0) + timedelta(seconds=16))["mails"]["liste"]) == 3)
v("la fenêtre de mails va jusqu'à l'heure de la demande", ag.recap_enregistre(db, uid, "2026-12-23")["contenu"]["periode_mails"]["fin"] == "2026-12-23T14:00+01:00" or "T14:0" in ag.recap_enregistre(db, uid, "2026-12-23")["contenu"]["periode_mails"]["fin"])

# ---------- routes avec récap ----------
r = adm.post("/api/assistant/actualiser")
j = adm.get("/api/assistant").get_json()
v("API : actualiser renvoie le récap, puis la lecture le retrouve (jour courant, heure de Paris)", r.status_code == 200 and r.get_json()["recap"]["jour"] == datetime.now(PARIS).date().isoformat() and j["recap"]["jour"] == r.get_json()["recap"]["jour"], r.get_json())
r2 = adm.post("/api/assistant/actualiser")
v("API : deux actualisations coup sur coup : la seconde est refusée (429)", r2.status_code == 429 and r2.get_json()["code"] == "trop_tot")

# ---------- notification : totaux seulement ----------
captures = []
ancien = server.envoyer_a_utilisateur
server.envoyer_a_utilisateur = lambda dbx, u, payload: captures.append(payload) or 1
with app.app_context():
    server.notifier_recap(server.get_db(), uid, recap)
server.envoyer_a_utilisateur = ancien
p = captures[0]; txt = json.dumps(p, ensure_ascii=False)
v("notification : « récap prêt » avec les totaux", p["titre"] == "Votre récap du jour est prêt" and "4 rendez-vous" in p["corps"] and "3 mails" in p["corps"] and p["url"] == "/?vue=assistant", p)
v("notification : jamais d'expéditeur, d'objet ni d'extrait sur l'écran verrouillé", not any(x in txt for x in ("Leboncoin", "Facture", "Société", "banque", "Clio", "RDV")), txt)

# ---------- confidentialité : journal et purge ----------
journal_txt = json.dumps(sql("select * from journal_activite"), ensure_ascii=False)
v("le journal d'activité ne contient aucun mail, objet ni jeton", not any(x in journal_txt for x in ("Facture", "Société Générale", "Nouveau message de Paul", "RT-secret", "AT-1")))
db.execute("insert or replace into recaps_assistant (utilisateur_id, jour, contenu, tentatives) values (?, '2026-12-01', '{}', 1)", (uid,)); db.commit()
ag.purger(db, maintenant(23))
v("purge : les récaps de plus de 7 jours disparaissent, les récents restent", ag.recap_enregistre(db, uid, "2026-12-01") is None and ag.recap_enregistre(db, uid, "2026-12-23") is not None)

# ---------- déconnexion ----------
r = adm.delete("/api/assistant/connexion")
v("déconnexion : l'autorisation est révoquée chez Google", r.status_code == 200 and ETAT["jeton_revoque"])
v("... jeton et récaps effacés", sql("select count(*) n from assistant_connexions")[0]["n"] == 0 and sql("select count(*) n from recaps_assistant")[0]["n"] == 0)
v("... et notée au journal", any("déconnecté son compte Google" in x["libelle"] for x in sql("select * from journal_activite")))
v("après déconnexion : plus rien à générer", ag.generer_recaps_du_matin(db, CLE, maintenant(24, 9), notifier) == 0)

# ---------- serveur non configuré ----------
del os.environ["GOOGLE_CLIENT_ID"]
j = adm.get("/api/assistant").get_json()
v("sans identifiants Google sur le serveur : l'interface l'indique", j["configure"] is False)
v("... et « Connecter » est refusé proprement (400)", adm.get("/api/assistant/connecter").status_code == 400)
v("... la tâche de 9h ne démarre pas", not ag.est_configure())

# ---------- suppression d'un compte admin : ses données Google partent avec lui ----------
os.environ["GOOGLE_CLIENT_ID"] = "client-test"
sec_id = sql("select id from utilisateurs where identifiant='t_sec'")[0]["id"]
ag.enregistrer_connexion(db, CLE, sec_id, "RT-sec", "sec@example.test")
db.execute("insert into recaps_assistant (utilisateur_id, jour, contenu, tentatives) values (?, '2026-12-23', '{}', 1)", (sec_id,)); db.commit()
adm.delete(f"/api/admins-secondaires/{sec_id}")
v("suppression d'un compte admin : sa connexion Google et ses récaps sont effacés", sql("select count(*) n from assistant_connexions where utilisateur_id=?", sec_id)[0]["n"] == 0 and sql("select count(*) n from recaps_assistant where utilisateur_id=?", sec_id)[0]["n"] == 0)

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
