import os, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_retours_")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server
app = server.app
app.config["PUSH_SYNCHRONE"] = True
if server.webpush is None: server.webpush = object()
ENVOIS = []
server.envoyer_notification = lambda abo, payload: (ENVOIS.append((abo["endpoint"], payload)) or "ok")
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond: echecs.append(nom); print("ECHEC", nom, detail)
with app.app_context():
    server.init_db(); db = server.get_db()
    from werkzeug.security import generate_password_hash as h
    coms = db.execute("select * from commerciaux where actif=1 order by id").fetchall(); c1, c2 = coms[0], coms[1]
    def mk(ident, role, cid=None, nom=None):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id,nom) values (?,?,?,?,?)", (ident, h("x-test-1234", method="pbkdf2:sha256"), role, cid, nom))
        return db.execute("select id from utilisateurs where identifiant=?", (ident,)).fetchone()["id"]
    uadm = mk("t_admin", "admin"); usec = mk("t_sec", "admin_secondaire", nom="Emy"); u1 = mk("t_com1", "commercial", c1["id"]); u2 = mk("t_com2", "commercial", c2["id"]); uani = mk("t_ani", "animateur")
    db.execute("update utilisateurs set acces_mandats = 0 where id = ?", (usec,))  # Emy sans accès au suivi mandat
    for uid, ep in ((u1, "https://web.push.apple.com/com1"), (usec, "https://web.push.apple.com/emy"), (uadm, "https://web.push.apple.com/adm")):
        db.execute("insert into push_abonnements (utilisateur_id,endpoint,p256dh,auth,cree_le) values (?,?,?,?,?)", (uid, ep, "p", "a", "2026-12-01 00:00:00"))
    db.commit()
def cli(i):
    c = app.test_client(); assert c.post("/api/login", json={"identifiant": i, "mot_de_passe": "x-test-1234"}).status_code == 200; return c
adm, emy, com1, com2, ani = cli("t_admin"), cli("t_sec"), cli("t_com1"), cli("t_com2"), cli("t_ani")
mk_d = lambda c, cl, vo: c.post("/api/dossiers", json={"client": cl, "voiture": vo, "plaque": "EL-429-XZ", "frais_intermediation": 590, "moyen_paiement": "CB", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 8000}).get_json()["id"]
did = mk_d(com1, "M. Pautrot", "Citroën DS3"); U = f"/api/suivi-ventes/{did}"
import sqlite3
def sql(q, *a, ecrire=False):
    d = sqlite3.connect(server.DB_PATH); d.row_factory = sqlite3.Row
    r = d.execute(q, a).fetchall(); 
    if ecrire: d.commit()
    d.close(); return r
def notifs(c): return c.get("/api/notifications").get_json()
def push_vers(ep): return [p for e, p in ENVOIS if e.endswith(ep)]

emy.put(U, json={"drive_acheteur": "Incomplet", "manquant_acheteur": "Carte grise\nContrôle technique"})
nt = notifs(com1); v("départ : 1 notification incomplète chez le commercial", len(nt) == 1 and nt[0]["type"] == "documents_incomplets", nt)
nid = nt[0]["id"]
v("Emy n'a encore rien", notifs(emy) == [] and notifs(adm) == [])
v("colonne commentaire : 0 au départ", [l for e in emy.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for l in c["lignes"] if l["dossier_id"] == did][0]["nb_commentaires"] == 0)

# --- commentaire
ENVOIS.clear()
r = com1.post(f"/api/notifications/{nid}/commenter", json={"texte": ""}); v("commentaire vide refusé (400)", r.status_code == 400, r.get_json())
r = com1.post(f"/api/notifications/{nid}/commenter", json={"texte": "x" * 2001}); v("commentaire trop long refusé (400)", r.status_code == 400)
r = com2.post(f"/api/notifications/{nid}/commenter", json={"texte": "pirate"}); v("un autre commercial ne peut pas commenter (404)", r.status_code == 404)
r = emy.post(f"/api/notifications/{nid}/commenter", json={"texte": "admin"}); v("un admin ne peut pas commenter à la place (404)", r.status_code == 404)
r = ani.post(f"/api/notifications/{nid}/commenter", json={"texte": "ani"}); v("animateur refusé (403)", r.status_code == 403)
v("rien n'est parti ni enregistré après les refus", ENVOIS == [] and notifs(emy) == [])
r = com1.post(f"/api/notifications/{nid}/commenter", json={"texte": "  Le client n'a plus sa carte grise, j'ai demandé un duplicata.  "})
v("commentaire accepté (201)", r.status_code == 201, r.get_json())
ne = notifs(emy)
v("Emy reçoit 1 notification « commentaire »", len(ne) == 1 and ne[0]["type"] == "retour_commentaire", ne)
v("auteur, véhicule, texte, dossier", ne and ne[0]["auteur"] == c1["nom"] and ne[0]["vehicule"] == "Citroën DS3 · M. Pautrot" and ne[0]["texte"] == "Le client n'a plus sa carte grise, j'ai demandé un duplicata." and ne[0]["dossier_id"] == did, ne)
v("seule Emy (qui a signalé) est prévenue, pas l'autre admin", notifs(adm) == [] and push_vers("adm") == [])
p = push_vers("emy")
v("push vers Emy avec le commentaire", len(p) == 1 and p[0]["titre"] == f"Commentaire de {c1['nom']}" and "duplicata" in p[0]["corps"] and p[0]["url"] == "/?vue=notifications&onglet=vente" and p[0]["nombre"] == 1, p)
v("Emy sans accès suivi mandat reçoit quand même la notification", len(ne) == 1)
v("la notification du commercial reste ouverte après un commentaire", len(notifs(com1)) == 1)
v("colonne commentaire : 1", [l for e in emy.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for l in c["lignes"] if l["dossier_id"] == did][0]["nb_commentaires"] == 1)
hist = emy.get(U + "/commentaires").get_json()
v("historique : texte, auteur, date", len(hist) == 1 and hist[0]["auteur"] == c1["nom"] and hist[0]["texte"].startswith("Le client n'a plus") and hist[0]["cree_le"], hist)
v("l'historique est réservé aux admins (403 commercial, 401 anonyme)", com1.get(U + "/commentaires").status_code == 403 and app.test_client().get(U + "/commentaires").status_code == 401)
r = com1.post(f"/api/notifications/{nid}/commenter", json={"texte": "Deuxième message"}); v("second commentaire possible", r.status_code == 201 and len(notifs(emy)) == 2)
v("historique du plus ancien au plus récent", [x["texte"] for x in emy.get(U + "/commentaires").get_json()][-1] == "Deuxième message")
with app.app_context():
    v("compteur de l'icône d'Emy compte ses notifications", server.compter_a_traiter(server.get_db(), server.get_db().execute("select * from utilisateurs where id=?", (usec,)).fetchone(), server.date_du_jour_paris()) == 2)

# --- lecture côté Emy
r = adm.post(f"/api/notifications/{ne[0]['id']}/lu"); v("un autre admin ne peut pas lire la notification d'Emy (404)", r.status_code == 404)
r = emy.post(f"/api/notifications/{ne[0]['id']}/lu"); v("Emy marque comme lu (200)", r.status_code == 200 and len(notifs(emy)) == 1)
emy.post("/api/notifications/tout-lire", json={"categorie": "mandat"}); v("tout-lire « mandat » ne touche pas ses notifications vente", len(notifs(emy)) == 1)
emy.post("/api/notifications/tout-lire", json={"categorie": "vente"}); v("tout-lire « vente » les marque lues", notifs(emy) == [])

# --- traité
ENVOIS.clear()
r = com2.post(f"/api/notifications/{nid}/traiter"); v("un autre commercial ne peut pas traiter (404)", r.status_code == 404)
r = com1.post(f"/api/notifications/{nid}/traiter"); v("Traité accepté (200)", r.status_code == 200, r.get_json())
v("la notification du commercial est fermée", notifs(com1) == [])
ne = notifs(emy); v("Emy reçoit « Dossier traité »", len(ne) == 1 and ne[0]["type"] == "retour_traite" and ne[0]["vehicule"] == "Citroën DS3 · M. Pautrot" and ne[0]["auteur"] == c1["nom"], ne)
p = push_vers("emy"); v("push « Dossier traité » vers Emy", len(p) == 1 and p[0]["titre"] == "Dossier traité" and "Citroën DS3" in p[0]["corps"] and "traité" in p[0]["corps"], p)
r = com1.post(f"/api/notifications/{nid}/traiter"); v("déjà traité : refusé (404), pas de doublon", r.status_code == 404 and len(notifs(emy)) == 1)
r = com1.post(f"/api/notifications/{nid}/commenter", json={"texte": "trop tard"}); v("commenter après traité : refusé", r.status_code == 404)
v("« traité » n'ajoute rien à la colonne commentaire", len(emy.get(U + "/commentaires").get_json()) == 2)

# --- dossier validé : pas d'actions traité/commenter
emy.put(U, json={"drive_acheteur": "Complet", "drive_vendeur": "Complet"})
nv = [x for x in notifs(com1) if x["type"] == "dossier_valide"][0]
r = com1.post(f"/api/notifications/{nv['id']}/traiter"); v("« traiter » refusé sur un dossier validé (404)", r.status_code == 404)
v("marquer comme lu fonctionne toujours pour le commercial", com1.post(f"/api/notifications/{nv['id']}/lu").status_code == 200 and notifs(com1) == [])

# --- repli : auteur inconnu -> tous les admins
emy.put(U, json={"drive_acheteur": "Incomplet", "manquant_acheteur": "RIB"})
nid2 = notifs(com1)[0]["id"]
sql("update notifications set auteur_id = NULL where id = ?", nid2, ecrire=True)
for x in (emy, adm): x.post("/api/notifications/tout-lire", json={})
com1.post(f"/api/notifications/{nid2}/traiter")
v("auteur inconnu : tous les comptes admin sont prévenus", len(notifs(emy)) == 1 and len(notifs(adm)) == 1)
v("l'animateur ne reçoit rien", notifs(ani) == [])

# --- nettoyage à la suppression
emy.put(U, json={"drive_acheteur": "Incomplet", "manquant_acheteur": "RIB 2"})
nid3 = notifs(com1)[0]["id"]; com1.post(f"/api/notifications/{nid3}/commenter", json={"texte": "avant suppression"})
adm.delete(f"/api/dossiers/{did}")
v("suppression du dossier : retours et commentaires supprimés", sql("select count(*) n from retours_suivi where dossier_id=?", did)[0]["n"] == 0 and sql("select count(*) n from suivi_commentaires where dossier_id=?", did)[0]["n"] == 0)
print(f"{n} vérifications OK" if not echecs else f"{len(echecs)} ECHECS sur {n}", "-- FINAL", "TOUT OK" if not echecs else "KO")
sys.exit(1 if echecs else 0)
