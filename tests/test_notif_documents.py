import os, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_notifdocs_")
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
    mk("t_admin", "admin"); mk("t_sec", "admin_secondaire", nom="Emy"); u1 = mk("t_com1", "commercial", c1["id"]); u2 = mk("t_com2", "commercial", c2["id"])
    for uid, ep in ((u1, "https://web.push.apple.com/com1"), (u2, "https://web.push.apple.com/com2")):
        db.execute("insert into push_abonnements (utilisateur_id,endpoint,p256dh,auth,cree_le) values (?,?,?,?,?)", (uid, ep, "p", "a", "2026-12-01 00:00:00"))
    db.commit()
def cli(i):
    c = app.test_client(); assert c.post("/api/login", json={"identifiant": i, "mot_de_passe": "x-test-1234"}).status_code == 200; return c
adm, emy, com1, com2 = cli("t_admin"), cli("t_sec"), cli("t_com1"), cli("t_com2")
r = com1.post("/api/dossiers", json={"client": "M. Pautrot", "voiture": "Citroën DS3", "plaque": "EL-429-XZ", "frais_intermediation": 590, "moyen_paiement": "CB", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 8000})
did = r.get_json()["id"]; U = f"/api/suivi-ventes/{did}"
r = com2.post("/api/dossiers", json={"client": "Mme Rigot", "voiture": "VW Golf", "plaque": "AA-111-AA", "frais_intermediation": 500, "moyen_paiement": "CB", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 8000}); did2 = r.get_json()["id"]
def notifs(c): return c.get("/api/notifications").get_json()
def push_vers(ep): return [p for e, p in ENVOIS if e.endswith(ep)]

v("départ : aucune notification", notifs(com1) == [] and ENVOIS == [])
# 1. Incomplet SANS manquant : rien
emy.put(U, json={"drive_acheteur": "Incomplet"})
v("Incomplet sans manquant écrit : aucune notification", notifs(com1) == [] and ENVOIS == [])
# 2. le manquant est écrit ensuite -> notification
emy.put(U, json={"manquant_acheteur": "Carte grise\nContrôle technique\nPièce d'identité"})
nt = notifs(com1)
v("manquant écrit alors que Incomplet : 1 notification", len(nt) == 1, nt)
v("type, auteur (Emy), véhicule", nt and nt[0]["type"] == "documents_incomplets" and nt[0]["auteur"] == "Emy" and nt[0]["vehicule"] == "Citroën DS3 · M. Pautrot" and nt[0]["dossier_id"] == did, nt)
v("texte : il manque tous les documents", nt and nt[0]["texte"] == "Documents acheteur incomplets. Il manque : Carte grise, Contrôle technique, Pièce d'identité", nt)
p = push_vers("com1")
v("push envoyé au téléphone du commercial concerné", len(p) == 1 and p[0]["titre"] == "Dossier incomplet" and "Citroën DS3 · M. Pautrot" in p[0]["corps"] and "Carte grise, Contrôle technique, Pièce d'identité" in p[0]["corps"], p)
v("push : nombre = 1 sur l'icône et url notifications", p and p[0]["nombre"] == 1 and p[0]["url"] == "/?vue=notifications&onglet=vente")
v("aucun push chez un autre commercial", push_vers("com2") == [] and notifs(com2) == [])
# 3. sans changement : pas de doublon
n_avant = len(ENVOIS)
emy.put(U, json={"manquant_acheteur": "Carte grise\nContrôle technique\nPièce d'identité"}); emy.put(U, json={"facture_com": "Oui"}); emy.put(U, json={"drive_acheteur": "Incomplet"})
v("réenregistrer la même chose ne renvoie rien", len(ENVOIS) == n_avant and len(notifs(com1)) == 1)
# 4. liste modifiée -> mise à jour de la même notification (pas d'empilement)
emy.put(U, json={"manquant_acheteur": "Carte grise"})
nt = notifs(com1)
v("liste modifiée : la notification est mise à jour (toujours 1)", len(nt) == 1 and nt[0]["texte"] == "Documents acheteur incomplets. Il manque : Carte grise", nt)
v("push renvoyé avec le même tag (remplace l'ancien)", len(push_vers("com1")) == 2 and push_vers("com1")[0]["tag"] == push_vers("com1")[1]["tag"])
# 5. vendeur aussi
emy.put(U, json={"drive_vendeur": "Incomplet", "manquant_vendeur": "Mandat signé"})
nt = notifs(com1)
v("vendeur incomplet + manquant : texte avec les deux côtés", len(nt) == 1 and nt[0]["texte"] == "Documents vendeur incomplets. Il manque : Mandat signé\nDocuments acheteur incomplets. Il manque : Carte grise", nt)
# 6. un seul côté complet : pas de validation
emy.put(U, json={"drive_acheteur": "Complet"})
v("acheteur Complet seul : pas « validé »", all(x["type"] != "dossier_valide" for x in notifs(com1)))
# 7. les deux Complet -> validé, l'ancien incomplet disparaît
emy.put(U, json={"drive_vendeur": "Complet"})
nt = notifs(com1)
v("les deux Complet : notification « dossier validé »", any(x["type"] == "dossier_valide" for x in nt), nt)
v("l'ancien « incomplet » non lu disparaît", all(x["type"] != "documents_incomplets" for x in nt) and len(nt) == 1, nt)
vn = [x for x in nt if x["type"] == "dossier_valide"][0]
v("texte validé + véhicule", vn["texte"] == "Documents vendeur et acheteur complets : le dossier est validé." and vn["vehicule"] == "Citroën DS3 · M. Pautrot")
pv = push_vers("com1")[-1]
v("push « Dossier validé »", pv["titre"] == "Dossier validé" and "Citroën DS3 · M. Pautrot" in pv["corps"] and "validé" in pv["corps"], pv)
n_avant = len(ENVOIS)
emy.put(U, json={"drive_vendeur": "Complet", "drive_acheteur": "Complet"})
v("déjà validé : pas de nouvelle notification", len(ENVOIS) == n_avant and len(notifs(com1)) == 1)
# 8. retour en arrière
emy.put(U, json={"drive_acheteur": "Incomplet", "manquant_acheteur": "RIB"})
nt = notifs(com1)
v("redevient incomplet : « validé » non lu remplacé par « incomplet »", len(nt) == 1 and nt[0]["type"] == "documents_incomplets" and "RIB" in nt[0]["texte"], nt)
# 9. déjà lue -> une nouvelle est créée
com1.post(f"/api/notifications/{nt[0]['id']}/lu")
v("marquée lue : disparaît", notifs(com1) == [])
emy.put(U, json={"manquant_acheteur": "RIB\nAssurance"})
v("après lecture, une nouvelle modification recrée une notification", len(notifs(com1)) == 1 and "Assurance" in notifs(com1)[0]["texte"])
# 10. incomplet -> vide / décoché : rien
n_avant = len(ENVOIS)
emy.put(U, json={"drive_acheteur": ""}); emy.put(U, json={"drive_acheteur": "Incomplet", "manquant_acheteur": ""})
v("effacer le manquant ou le statut : aucune notification", len(ENVOIS) == n_avant)
# 11. admin principal aussi
adm.put(U, json={"manquant_acheteur": "Facture"})
v("l'admin principal déclenche aussi (auteur = identifiant si pas de nom)", any(x["auteur"] == "t_admin" and "Facture" in x["texte"] for x in notifs(com1)), notifs(com1))
# 12. sécurité / isolation
v("un commercial ne voit pas les notifications d'un autre", notifs(com2) == [])
v("le commercial ne peut pas déclencher (PUT refusé)", com1.put(U, json={"drive_acheteur": "Complet"}).status_code == 403)
nt = notifs(com1)[0]
v("un autre commercial ne peut pas marquer lue la notification", com2.post(f"/api/notifications/{nt['id']}/lu").status_code == 404)
v("les admins n'ont pas de notification dans la rubrique", notifs(adm) == [] and notifs(emy) == [])
# 13. 2e dossier -> chez le bon commercial
emy.put(f"/api/suivi-ventes/{did2}", json={"drive_vendeur": "Complet", "drive_acheteur": "Complet"})
v("autre dossier : la notification va à SON commercial", any(x["dossier_id"] == did2 and x["type"] == "dossier_valide" for x in notifs(com2)) and all(x["dossier_id"] != did2 for x in notifs(com1)))
v("push du 2e dossier vers com2 seulement", any("VW Golf" in p["corps"] for p in push_vers("com2")) and not any("VW Golf" in p["corps"] for p in push_vers("com1")))
# 14. suppression du dossier
com2.delete(f"/api/dossiers/{did2}")
v("dossier supprimé : sa notification disparaît", notifs(com2) == [])
# 15. échec d'envoi : l'enregistrement du suivi aboutit quand même
server.envoyer_notification = lambda abo, payload: (_ for _ in ()).throw(RuntimeError("panne push"))
r = emy.put(U, json={"manquant_acheteur": "Panne test"})
v("panne du service push : le suivi s'enregistre quand même", r.status_code == 200 and r.get_json()["manquant_acheteur"] == "Panne test", r.get_data(as_text=True)[:200])
# 15b. catégories : « tout marquer comme lu » ne touche que la catégorie demandée
server.envoyer_notification = lambda abo, payload: (ENVOIS.append((abo["endpoint"], payload)) or "ok")
v("le push d'un dossier ouvre l'onglet Suivi vente", ENVOIS and all(p["url"] == "/?vue=notifications&onglet=vente" for e, p in ENVOIS if p["titre"].startswith("Dossier")))
with app.app_context():
    d = server.get_db(); cid = d.execute("select commercial_id from utilisateurs where identifiant='t_com1'").fetchone()[0]
    d.execute("insert into notifications (commercial_id, mandat_id, type, auteur, vehicule, texte, cree_le) values (?, 999, 'commentaire', 'Steven', 'Clio', 'À rappeler', '2026-12-10 10:00:00')", (cid,)); d.commit()
types = lambda: sorted(x["type"] for x in notifs(com1))
v("départ : un commentaire de mandat et une notification de dossier", types() == ["commentaire", "documents_incomplets"], types())
com1.post("/api/notifications/tout-lire", json={"categorie": "vente"})
v("« tout lire » catégorie vente : un « Dossier incomplet » reste (il demande Traité ou Commentaire)", types() == ["commentaire", "documents_incomplets"], types())
com1.post("/api/notifications/tout-lire", json={"categorie": "mandat"})
v("« tout lire » catégorie mandat : le commentaire de mandat est lu, le dossier incomplet reste", types() == ["documents_incomplets"], types())
com1.post("/api/notifications/tout-lire", json={})
v("« tout lire » sans catégorie : le dossier incomplet reste toujours", types() == ["documents_incomplets"], types())
emy.put(U, json={"drive_acheteur": "Complet", "drive_vendeur": "Complet"})
v("dossier validé (remplace l'incomplet) : « tout lire » catégorie vente le marque lu", types() == ["dossier_valide"], types())
com1.post("/api/notifications/tout-lire", json={"categorie": "vente"})
v("… et il est lu", types() == [])
# 16. résumé du matin : libellé neutre
with app.app_context():
    d = server.get_db(); user = d.execute("select * from utilisateurs where identifiant='t_com1'").fetchone()
    d.execute("insert into notifications (commercial_id, mandat_id, type, auteur, vehicule, texte, cree_le) values (?, 998, 'commentaire', 'Steven', 'Clio', 'x', '2026-12-10 10:00:00')", (user['commercial_id'],)); d.commit()
    pr = server.payload_rappels(d, user, server.date_du_jour_paris())
    v("résumé du matin : « notification(s) non lue(s) »", pr and "non lue" in pr["titre"] and "commentaire" not in pr["titre"], pr)
    cols = [r[1] for r in d.execute("pragma table_info(notifications)")]
    v("colonne dossier_id présente", "dossier_id" in cols)
print(f"{n} vérifications OK" if not echecs else f"{len(echecs)} ECHECS sur {n}")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL ECHEC")
sys.exit(1 if echecs else 0)
