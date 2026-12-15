import os, sys, tempfile, sqlite3, json
from datetime import datetime, timedelta
DATA = tempfile.mkdtemp(prefix="hse_journal_")
os.environ["DATA_DIR"] = DATA
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server, journal
from werkzeug.security import generate_password_hash as h
app = server.app
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond:
        echecs.append(nom); print("ECHEC", nom, detail)

MDP = "x-test-1234"
with app.app_context():
    server.init_db()
    db = server.get_db()
    ent = db.execute("select id from entreprises order by id").fetchone()["id"]
    c1 = db.execute("select id from commerciaux where actif=1 order by id").fetchone()["id"]
    for ident, role, cid, nom in (("t_admin", "admin", None, "Steven"), ("t_sec", "admin_secondaire", None, "Emy"), ("t_com", "commercial", c1, "Awa"), ("t_anim", "animateur", None, "Alex")):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id,nom) values (?,?,?,?,?)", (ident, h(MDP, method="pbkdf2:sha256"), role, cid, nom))
    db.execute("delete from journal_activite"); db.commit()
def sql(requete, *p):
    c = sqlite3.connect(server.DB_PATH); c.row_factory = sqlite3.Row
    r = [dict(x) for x in c.execute(requete, p)]; c.close(); return r
def cli(ident):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": MDP}); assert r.status_code == 200, (ident, r.status_code); return c
def dernier():
    r = sql("select * from journal_activite order by id desc limit 1"); return r[0] if r else None
def nb(): return sql("select count(*) n from journal_activite")[0]["n"]
def lignes(e): return (json.loads(e["detail"]) if e and e["detail"] else {"lignes": []})["lignes"]
anon = app.test_client(); adm, sec, com, anim = cli("t_admin"), cli("t_sec"), cli("t_com"), cli("t_anim")

# --- connexions
e = sql("select * from journal_activite where libelle = \"s'est connecté\" order by id")
v("chaque connexion réussie est notée avec le compte et son rôle", [x["utilisateur_nom"] for x in e] == ["Steven", "Emy", "Awa", "Alex"] and e[0]["role"] == "admin" and e[0]["categorie"] == "connexion")
avant = nb()
anon.post("/api/login", json={"identifiant": "t_admin", "mot_de_passe": "faux"})
e = dernier()
v("échec sur un compte existant : noté, sans mot de passe", "Échec de connexion" in e["libelle"] and "t_admin" in e["libelle"] and "faux" not in json.dumps(e) and e["utilisateur_id"] is None)
anon.post("/api/login", json={"identifiant": "MOTDEPASSE-TAPE-ICI-9", "mot_de_passe": "x"})
e = dernier()
v("identifiant inconnu : l'identifiant saisi n'est PAS conservé", "inconnu" in e["libelle"] and "MOTDEPASSE" not in json.dumps(e))
v("l'adresse IP est conservée", e["ip"] is not None)

# --- lectures : rien n'est noté
avant = nb()
for chemin in ("/api/dossiers", "/api/mandats", "/api/me", "/api/commerciaux", "/api/entreprises"):
    adm.get(chemin)
v("les simples consultations ne sont jamais notées", nb() == avant)

# --- dossiers
r = adm.post("/api/dossiers", json={"commercial_id": c1, "client": "Dupont Jean", "voiture": "Clio V", "plaque": "AA-123-BB", "frais_intermediation": 890, "moyen_paiement": "CB"})
did = r.get_json()["id"]; e = dernier()
v("création d'un dossier : notée avec le client et la voiture", r.status_code == 201 and e["categorie"] == "creation" and "Dupont Jean" in e["libelle"] and "Clio V" in e["libelle"] and e["utilisateur_nom"] == "Steven" and e["cible_id"] == did)
v("... avec les valeurs saisies", any(l[0] == "Client" and l[1] == "Dupont Jean" for l in lignes(e)) and any(l[0] == "Frais d'intermédiation" and l[1] == 890 for l in lignes(e)))
v("... le commercial est affiché par son nom, pas par son numéro", any(l[0] == "Commercial" and not str(l[1]).isdigit() for l in lignes(e)))
avant = nb()
r = adm.put(f"/api/dossiers/{did}", json={"frais_intermediation": 990})
e = dernier()
v("modification : notée avec l'ancienne et la nouvelle valeur", r.status_code == 200 and e["categorie"] == "modification" and ["Frais d'intermédiation", 890, 990] in lignes(e), lignes(e))
v("... seuls les champs modifiés apparaissent (le client n'est pas listé)", all(l[0] != "Client" for l in lignes(e)))
avant = nb()
adm.put(f"/api/dossiers/{did}", json={"frais_intermediation": 990})
v("une modification qui ne change rien n'est pas notée", nb() == avant)
avant = nb()
r = adm.put(f"/api/dossiers/{did}", json={"moyen_paiement": "Bitcoin"})
v("une requête refusée (400) n'est pas notée", r.status_code == 400 and nb() == avant, r.status_code)
r = adm.post("/api/dossiers", json={"commercial_id": c1, "client": "", "voiture": "X"})
r = adm.put(f"/api/dossiers/{did}", json={"commercial_id": 99999})
v("commercial inconnu à la modification : refusé (400), pas d'erreur serveur, rien de noté", r.status_code == 400 and nb() == avant, r.status_code)
for vide in ({"client": ""}, {"voiture": "   "}, {"client": "", "voiture": ""}):
    r = adm.put(f"/api/dossiers/{did}", json=vide)
    v(f"dossier sans client ou sans voiture refusé : {vide}", r.status_code == 400 and nb() == avant, r.status_code)
v("... et le dossier est intact", sql("select client, voiture from dossiers where id=?", did)[0] == {"client": "Dupont Jean", "voiture": "Clio V"})
v("une création refusée n'est pas notée", r.status_code == 400 and nb() == avant)
adm.put(f"/api/dossiers/{did}/livre", json={"livre": True})
e = dernier()
v("dossier marqué livré : noté", "Dupont Jean" in e["libelle"] and any(l[0] == "Livré" for l in lignes(e)), e)
r = com.put(f"/api/dossiers/{did}", json={"frais_intermediation": 1000})
e = dernier()
v("un commercial qui modifie son propre dossier est noté avec son nom et son rôle", r.status_code == 200 and e["utilisateur_nom"] == "Awa" and e["role"] == "commercial" and ["Frais d'intermédiation", 990, 1000] in lignes(e), e)
avant = nb()
r = anim.put(f"/api/dossiers/{did}", json={"frais_intermediation": 5})
v("un animateur (lecture seule) est refusé et rien n'est noté", r.status_code == 403 and nb() == avant, r.status_code)
r = adm.delete(f"/api/dossiers/{did}")
e = dernier()
v("suppression : notée, avec de quoi reconstituer le dossier", r.status_code == 200 and e["categorie"] == "suppression" and "Dupont Jean" in e["libelle"] and any(l[0] == "Plaque" and l[1] == "AA-123-BB" for l in lignes(e)) and any(l[0] == "Frais d'intermédiation" for l in lignes(e)))

# --- suivi de vente
r = adm.post("/api/dossiers", json={"commercial_id": c1, "client": "Martin", "voiture": "Golf", "frais_intermediation": 500, "moyen_paiement": "CB"}); did2 = r.get_json()["id"]
adm.put(f"/api/suivi-ventes/{did2}", json={"drive_acheteur": "Complet", "manquant_vendeur": "Carte grise"})
e = dernier()
v("suivi de vente (première saisie) : noté avec les champs renseignés", "suivi de vente" in e["libelle"] and "Martin" in e["libelle"] and any(l[0] == "Drive acheteur" and l[2] == "Complet" for l in lignes(e)), lignes(e))
adm.put(f"/api/suivi-ventes/{did2}", json={"drive_acheteur": "Incomplet"})
e = dernier()
v("suivi de vente : modification avec avant/après", ["Drive acheteur", "Complet", "Incomplet"] in lignes(e), lignes(e))

# --- mandats
r = adm.post("/api/mandats", json={"marque": "Renault", "modele": "Clio", "commercial_id": c1, "prix_affiche": 9000, "prix_net_vendeur": 8000, "date_entree_stock": "2026-12-01"})
mid = r.get_json()["id"]; e = dernier()
v("création de mandat notée", e["categorie"] == "creation" and "Renault Clio" in e["libelle"] and e["cible_id"] == mid)
adm.put(f"/api/mandats/{mid}", json={"marque": "Renault", "modele": "Clio", "commercial_id": c1, "prix_affiche": 8500, "prix_net_vendeur": 8000, "date_entree_stock": "2026-12-01"})
e = dernier()
v("changement de prix de mandat : ancien et nouveau prix", ["Prix affiché", 9000, 8500] in lignes(e), lignes(e))
adm.post(f"/api/mandats/{mid}/relance", json={})
e = dernier()
v("relance de mandat notée", "relance" in e["libelle"] and any(l[0] == "Dernier appel" for l in lignes(e)), e)
r = adm.post("/api/mandats", json={"marque": "Peugeot", "modele": "208", "commercial_id": c1, "prix_affiche": 7000, "date_entree_stock": "2026-12-01"}); mid2 = r.get_json()["id"]
r = adm.post(f"/api/mandats/{mid2}/vendu", json={"commercial_id": c1, "client": "Bernard", "voiture": "Peugeot 208", "frais_intermediation": 600, "moyen_paiement": "CB"})
e = dernier()
v("mandat vendu : noté (le mandat disparaît du suivi)", r.status_code == 201 and "transformé en dossier de vente" in e["libelle"] and "Peugeot 208" in e["libelle"], e)
r = adm.delete(f"/api/mandats/{mid}")
e = dernier()
v("suppression de mandat notée avec ses valeurs", e["categorie"] == "suppression" and "Renault Clio" in e["libelle"] and any(l[0] == "Prix affiché" for l in lignes(e)))
r = com.post("/api/mandats", json={"marque": "Kia", "modele": "Rio", "prix_affiche": 5000, "date_entree_stock": "2026-12-01"})
e = dernier()
v("un commercial qui crée un mandat est noté avec son nom et son rôle", r.status_code == 201 and e["utilisateur_nom"] == "Awa" and e["role"] == "commercial")

# --- entreprises, commerciaux, charges, avis, recherches
r = adm.post("/api/entreprises", json={"nom": "Agence Test", "couleur": "#112233"}); eid = r.get_json()["id"]
v("création d'entreprise notée", "Agence Test" in dernier()["libelle"])
adm.put(f"/api/entreprises/{eid}", json={"nom": "Agence Test 2"})
v("renommage d'entreprise : avant → après", ["Nom", "Agence Test", "Agence Test 2"] in lignes(dernier()))
r = adm.post("/api/commerciaux", json={"nom": "Karim Test", "entreprise_id": eid, "identifiant": "karim_t", "mot_de_passe": "MotDePasse-Secret-77", "taux": 0.1}); kid = r.get_json()["id"]
e = dernier()
v("création de commercial notée, sans son mot de passe", r.status_code == 201 and "Karim Test" in e["libelle"] and "MotDePasse-Secret-77" not in json.dumps(e) and "password" not in json.dumps(e).lower())
adm.put(f"/api/commerciaux/{kid}", json={"taux": 0.15})
e = dernier()
v("changement de taux : avant/après", any(l[0] == "Taux" and l[1] == 0.1 and l[2] == 0.15 for l in lignes(e)), lignes(e))
r = adm.delete(f"/api/commerciaux/{kid}")
v("suppression de commercial notée", r.status_code == 200 and "supprimé" in dernier()["libelle"] and "Karim Test" in dernier()["libelle"], dernier())
r = adm.post("/api/charges-fixes", json={"entreprise_id": ent, "mois": "2026-12", "nom": "Loyer", "montant": 1200}); cfid = r.get_json()["id"]
v("charge fixe créée, notée", "Loyer" in dernier()["libelle"])
adm.put(f"/api/charges-fixes/{cfid}", json={"entreprise_id": ent, "mois": "2026-12", "nom": "Loyer", "montant": 1300})
v("charge fixe modifiée : 1200 → 1300", ["Montant", 1200, 1300] in lignes(dernier()), lignes(dernier()))
adm.delete(f"/api/charges-fixes/{cfid}")
v("charge fixe supprimée, notée", dernier()["categorie"] == "suppression")
r = adm.post("/api/recherches-clients", json={"nom": "Leroy", "prenom": "Paul", "telephone": "0612345678", "marque": "Audi", "commercial_id": c1})
rid = (r.get_json() or {}).get("id")
v("recherche client créée, notée", r.status_code == 201 and "Leroy" in dernier()["libelle"], (r.status_code, r.get_json()))
if rid:
    adm.delete(f"/api/recherches-clients/{rid}")
    v("recherche client supprimée, notée", dernier()["categorie"] == "suppression" and "Leroy" in dernier()["libelle"])

# --- comptes et sécurité
r = adm.post("/api/admins-secondaires", json={"nom": "Gestion", "identifiant": "gestion", "mot_de_passe": "Mdp-Gestion-4242"}); gid = r.get_json()["id"]
e = dernier()
v("création d'un compte admin : notée en « sécurité », sans mot de passe ni empreinte", e["categorie"] == "securite" and "Gestion" in e["libelle"] and "Mdp-Gestion-4242" not in json.dumps(e) and "pbkdf2" not in json.dumps(e) and "password" not in json.dumps(e).lower())
adm.put(f"/api/admins-secondaires/{gid}", json={"acces_mandats": False})
v("retrait de l'accès suivi mandat : avant 1 → après 0", ["Accès suivi mandat", 1, 0] in lignes(dernier()), lignes(dernier()))
adm.delete(f"/api/admins-secondaires/{gid}")
e = dernier()
v("suppression d'un compte admin notée, sans empreinte de mot de passe", e["categorie"] == "securite" and "Gestion" in e["libelle"] and "pbkdf2" not in json.dumps(e))
r = adm.post("/api/animateurs", json={"nom": "Lucie", "identifiant": "lucie_a", "mot_de_passe": "Anim-Secret-9"})
v("création d'un animateur notée sans mot de passe", "Lucie" in dernier()["libelle"] and "Anim-Secret-9" not in json.dumps(dernier()))
adm.put("/api/mon-nom", json={"nom": "Steven P"})
e = dernier()
v("changement de nom affiché noté avec le nouveau nom", "nom affiché" in e["libelle"] and ["Nom", "Steven P"] in lignes(e), e)
r = adm.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": MDP, "nouveau_mot_de_passe": "Nouveau-Mdp-5555"})
e = dernier()
v("changement de mot de passe noté, sans aucun mot de passe", r.status_code == 200 and "mot de passe" in e["libelle"] and e["detail"] is None and "Nouveau-Mdp-5555" not in json.dumps(e) and MDP not in json.dumps(e))
avant = nb()
r = adm.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": "mauvais", "nouveau_mot_de_passe": "Autre-Mdp-8888"})
v("changement de mot de passe refusé : non noté", r.status_code == 400 and nb() == avant)
r = adm.post("/api/export-excel")
v("export Excel noté", r.status_code == 200 and "exporté" in dernier()["libelle"] and dernier()["categorie"] == "export", (r.status_code, dernier()))

# --- ce qui ne doit JAMAIS apparaître
with app.app_context():
    autre = server.get_db().execute("select id from utilisateurs where identifiant='t_sec'").fetchone()["id"]
adm.post(f"/api/messagerie/{autre}", json={"texte": "Message très confidentiel XYZ123"})
tout = json.dumps(sql("select * from journal_activite"), ensure_ascii=False)
v("la messagerie n'entre pas dans le journal", "confidentiel" not in tout and "XYZ123" not in tout and "messagerie" not in tout.lower())
secrets_ = ("Nouveau-Mdp-5555", "Mdp-Gestion-4242", "MotDePasse-Secret-77", "Anim-Secret-9", MDP, "pbkdf2", "password_hash")
v("aucun mot de passe ni empreinte nulle part dans le journal", not any(s in tout for s in secrets_), [s for s in secrets_ if s in tout])

# --- lecture du journal par l'API
v("API journal : anonyme 401", anon.get("/api/journal").status_code == 401)
v("API journal : admin secondaire, commercial et animateur refusés (403)", all(c.get("/api/journal").status_code == 403 for c in (sec, com, anim)))
r = adm.get("/api/journal?limite=5"); j = r.get_json()
v("API journal : l'admin lit les 5 plus récentes, la plus récente d'abord", r.status_code == 200 and len(j["entrees"]) == 5 and j["entrees"][0]["id"] > j["entrees"][1]["id"] and j["suivant"] == j["entrees"][-1]["id"])
v("API journal : la liste des comptes pour le filtre", "Steven" in j["acteurs"] and "Awa" in j["acteurs"])
vus = {x["id"] for x in j["entrees"]}; page2 = adm.get(f"/api/journal?limite=5&avant={j['suivant']}").get_json()
v("API journal : pagination sans doublon", len(page2["entrees"]) == 5 and not (vus & {x["id"] for x in page2["entrees"]}))
toutes = []; curseur = None
while True:
    p = adm.get("/api/journal?limite=300" + (f"&avant={curseur}" if curseur else "")).get_json(); toutes += p["entrees"]; curseur = p["suivant"]
    if not curseur: break
v("API journal : on peut tout parcourir", len(toutes) == nb())
v("filtre par compte", all(x["utilisateur"] == "Awa" for x in adm.get("/api/journal?utilisateur=Awa").get_json()["entrees"]) and len(adm.get("/api/journal?utilisateur=Awa").get_json()["entrees"]) >= 2)
v("filtre par catégorie", all(x["categorie"] == "suppression" for x in adm.get("/api/journal?categorie=suppression").get_json()["entrees"]) and len(adm.get("/api/journal?categorie=suppression").get_json()["entrees"]) >= 4)
rq = adm.get("/api/journal?q=Martin").get_json()["entrees"]
v("recherche texte (client)", len(rq) >= 1 and all("Martin" in json.dumps(x, ensure_ascii=False) for x in rq))
v("recherche avec caractères spéciaux : pas d'erreur", adm.get("/api/journal?q=%25%27%22").status_code == 200)
v("paramètres invalides : 400", adm.get("/api/journal?limite=abc").status_code == 400 and adm.get("/api/journal?avant=x").status_code == 400)
v("limite bornée à 300", len(adm.get("/api/journal?limite=100000").get_json()["entrees"]) <= 300)
v("catégorie inconnue ignorée (pas d'injection)", adm.get("/api/journal?categorie=x'%20OR%201=1").status_code == 200)

# --- le journal garde les noms même si un compte disparaît
v("les actions d'un compte supprimé restent lisibles", any(x["utilisateur"] == "Steven" for x in toutes))

# --- purge
conn = sqlite3.connect(server.DB_PATH)
conn.execute("insert into journal_activite (cree_le, categorie, libelle) values (?, 'connexion', 'très ancienne')", ((datetime.utcnow() - timedelta(days=500)).strftime("%Y-%m-%d %H:%M:%S"),))
conn.execute("insert into journal_activite (cree_le, categorie, libelle) values (?, 'connexion', 'récente')", ((datetime.utcnow() - timedelta(days=100)).strftime("%Y-%m-%d %H:%M:%S"),))
conn.commit()
journal.purger(conn); conn.close()
rest = [x["libelle"] for x in sql("select libelle from journal_activite")]
v("purge : plus de 400 jours supprimé, le reste conservé", "très ancienne" not in rest and "récente" in rest)

# --- un incident du journal ne casse jamais l'action
original = journal._inserer
def casse(*a, **k): raise sqlite3.OperationalError("disque plein")
journal._inserer = casse
r = adm.post("/api/dossiers", json={"commercial_id": c1, "client": "Resilience", "voiture": "Zoe", "frais_intermediation": 300, "moyen_paiement": "CB"})
v("journal en panne : la création du dossier réussit quand même", r.status_code == 201 and len(sql("select id from dossiers where client='Resilience'")) == 1)
r = anon.post("/api/login", json={"identifiant": "t_sec", "mot_de_passe": MDP})
v("journal en panne : la connexion réussit quand même", r.status_code == 200)
journal._inserer = original
adm.put(f"/api/dossiers/{sql('select id from dossiers where client=?', 'Resilience')[0]['id']}", json={"frais_intermediation": 310})
v("journal rétabli : il réenregistre", "Resilience" in dernier()["libelle"])

# --- migration : une base ancienne sans la table est complétée au démarrage
anc = os.path.join(tempfile.mkdtemp(prefix="hse_journal_mig_"), "app.db")
c = sqlite3.connect(anc); c.executescript("create table entreprises (id integer primary key, nom text not null, couleur text not null, objectif_ca_ht_brut real); insert into entreprises (nom,couleur) values ('X','#000');"); c.commit(); c.close()
server.DB_PATH, ancien_chemin = type(server.DB_PATH)(anc), server.DB_PATH
server.init_db()
c = sqlite3.connect(anc)
v("migration : la table journal_activite est créée sur une base ancienne", c.execute("select count(*) from sqlite_master where name='journal_activite'").fetchone()[0] == 1)
server.init_db()
v("migration idempotente", c.execute("select count(*) from entreprises").fetchone()[0] == 1)
c.close(); server.DB_PATH = ancien_chemin

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
