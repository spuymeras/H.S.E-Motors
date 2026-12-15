import os, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_suivi_")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server
app = server.app
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond:
        echecs.append(nom); print("ECHEC", nom, detail)
with app.app_context():
    server.init_db()
    db = server.get_db()
    from werkzeug.security import generate_password_hash as h
    ent = db.execute("select id from entreprises order by id").fetchall()
    coms = db.execute("select * from commerciaux where actif=1 order by id").fetchall()
    c1 = coms[0]
    autre = [c for c in coms if c["entreprise_id"] != c1["entreprise_id"]][0]
    def mk(ident, role, cid=None):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id) values (?,?,?,?)", (ident, h("x-test-1234", method="pbkdf2:sha256"), role, cid))
    mk("t_admin", "admin"); mk("t_sec", "admin_secondaire"); mk("t_anim", "animateur"); mk("t_com", "commercial", c1["id"])
    db.commit()
def cli(ident):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": "x-test-1234"}); assert r.status_code == 200, (ident, r.status_code); return c
anon = app.test_client()
adm, sec, anim, com = cli("t_admin"), cli("t_sec"), cli("t_anim"), cli("t_com")

# droits
v("anonyme refusé (GET)", anon.get("/api/suivi-ventes").status_code == 401)
v("anonyme refusé (PUT)", anon.put("/api/suivi-ventes/1", json={"facture_com": "Oui"}).status_code == 401)
v("commercial refusé (GET)", com.get("/api/suivi-ventes").status_code == 403)
v("commercial refusé (PUT)", com.put("/api/suivi-ventes/1", json={"facture_com": "Oui"}).status_code == 403)
v("animateur refusé (GET)", anim.get("/api/suivi-ventes").status_code == 403)
v("animateur refusé (PUT)", anim.put("/api/suivi-ventes/1", json={"facture_com": "Oui"}).status_code == 403)
v("admin accepté", adm.get("/api/suivi-ventes").status_code == 200)
v("admin secondaire accepté", sec.get("/api/suivi-ventes").status_code == 200)

# structure + remplissage automatique : un dossier créé par le commercial apparaît tout seul dans SON tableau
r = com.post("/api/dossiers", json={"client": "M. Pautrot", "voiture": "Citroën DS3", "plaque": "EL-429-XZ", "frais_intermediation": 590, "moyen_paiement": "CB", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 8000})
v("le commercial crée un dossier", r.status_code == 201, r.get_json())
did = r.get_json()["id"]
d = adm.get("/api/suivi-ventes").get_json()
v("une entrée par entreprise", [e["id"] for e in d] == [e["id"] for e in ent], [e["id"] for e in d])
cible = [c for e in d for c in e["commerciaux"] if c["id"] == c1["id"]][0]
lignes = [l for l in cible["lignes"] if l["dossier_id"] == did]
v("le dossier est dans le tableau de SON commercial", len(lignes) == 1)
l = lignes[0]
v("voiture/plaque/client/frais/moyen repris du dossier", (l["voiture"], l["plaque"], l["client"], l["frais_inter"], l["moyen_paiement"]) == ("Citroën DS3", "EL-429-XZ", "M. Pautrot", 590, "CB"), l)
v("montant total TTC = frais inter", l["montant_total_ttc"] == 590)
v("colonnes manuelles vides au départ", l["date_encaissement"] == "" and l["montant_cashsentinel"] is None and l["frais_cashsentinel"] is None and l["date_cashsentinel"] == "" and all(l[c] == "" for c in server.SUIVI_CHAMPS_DOCUMENTS + server.SUIVI_CHAMPS_TEXTE + server.SUIVI_CHAMPS_FAIT))
def ligne_suivi(dossier_id):
    return [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] == dossier_id][0]
v("« livré » : faux au départ", ligne_suivi(did)["livre"] is False)
r = com.put(f"/api/dossiers/{did}/livre", json={"livre": True}); v("le commercial déclare la voiture livrée sur son dossier", r.status_code == 200 and r.get_json()["livre"] is True, r.get_json())
v("le suivi affiche aussitôt « livré »", ligne_suivi(did)["livre"] is True)
v("« livré » ne touche à aucune autre information de la ligne", {k: v_ for k, v_ in ligne_suivi(did).items() if k != "livre"} == {k: v_ for k, v_ in l.items() if k != "livre"})
others = [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] != did]
v("les autres dossiers ne sont pas marqués livrés", all(x["livre"] is False for x in others))
r = com.put(f"/api/dossiers/{did}/livre", json={"livre": False}); v("le commercial décoche « livré »", r.status_code == 200)
v("le suivi n'affiche plus « livré »", ligne_suivi(did)["livre"] is False)
com.put(f"/api/dossiers/{did}/livre", json={"livre": True})
v("un admin voit aussi « livré » (admin secondaire)", [x for e in sec.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] == did][0]["livre"] is True)
v("le suivi ne permet pas de modifier « livré » (champ réservé au commercial)", adm.put(f"/api/suivi-ventes/{did}", json={"livre": False}).status_code == 400 and ligne_suivi(did)["livre"] is True)
v("absent du tableau d'un autre commercial", all(x["dossier_id"] != did for e in d for c in e["commerciaux"] if c["id"] != c1["id"] for x in c["lignes"]))
v("le commercial ne voit pas les autres dossiers via cette route", com.get("/api/suivi-ventes").status_code == 403)

# saisie
U = f"/api/suivi-ventes/{did}"
r = adm.put(U, json={"date_encaissement": "2026-12-03", "montant_cashsentinel": "49.9", "frais_cashsentinel": "12,5".replace(",", "."), "date_cashsentinel": "2026-12-05", "drive_acheteur": "Incomplet", "manquant_acheteur": "CNI", "drive_vendeur": "Complet", "facture_com": "Oui"})
j = r.get_json(); v("admin enregistre plusieurs champs", r.status_code == 200 and j["drive_acheteur"] == "Incomplet" and j["drive_vendeur"] == "Complet" and j["montant_cashsentinel"] == 49.9 and j["frais_cashsentinel"] == 12.5 and j["date_cashsentinel"] == "2026-12-05" and j["facture_com"] == "Oui" and j["date_encaissement"] == "2026-12-03", j)
row = db_row = None
with app.app_context():
    row = server.get_db().execute("select * from suivi_ventes where dossier_id=?", (did,)).fetchone()
v("total TTC = frais inter (590) + montant CashSentinel (49,9) = 639,9", j["montant_total_ttc"] == 639.9, j["montant_total_ttc"])
v("frais CashSentinel (12,5) NON compté dans le total", j["frais_cashsentinel"] == 12.5 and j["montant_total_ttc"] == 639.9)
v("enregistré en base", row is not None and row["drive_acheteur"] == "Incomplet" and row["drive_vendeur"] == "Complet" and row["manquant_acheteur"] == "CNI")
r = sec.put(U, json={"facture_inter": "Oui"}); v("admin secondaire enregistre aussi", r.status_code == 200 and r.get_json()["facture_inter"] == "Oui" and r.get_json()["drive_acheteur"] == "Incomplet", r.get_json())
r = adm.put(U, json={"drive_acheteur": ""}); v("effacer un statut", r.get_json()["drive_acheteur"] == "" and r.get_json()["facture_inter"] == "Oui")
r = adm.put(U, json={"montant_cashsentinel": ""}); v("effacer un montant", r.get_json()["montant_cashsentinel"] is None and r.get_json()["montant_total_ttc"] == 590, r.get_json())
r = adm.put(U, json={"date_encaissement": "", "date_cashsentinel": "", "frais_cashsentinel": ""}); j = r.get_json(); v("effacer dates et frais", j["date_encaissement"] == "" and j["date_cashsentinel"] == "" and j["frais_cashsentinel"] is None, j)
r = adm.put(U, json={"facture_com": ""}); v("décocher une facture", r.get_json()["facture_com"] == "" and r.get_json()["facture_inter"] == "Oui")
r = adm.put(U, json={"facture_presta": "Oui"}); v("cocher une facture", r.get_json()["facture_presta"] == "Oui")
adm.put(U, json={"facture_com": "Oui"})
v("la colonne supprimée n'est plus renvoyée par l'API", "cashsentinel" not in [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"]][0])
v("lecture : les valeurs saisies reviennent bien dans le tableau", [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] == did][0]["facture_com"] == "Oui")

# validations
for nom, payload in [("colonne « CashSentinel » supprimée : plus acceptée", {"cashsentinel": "Oui"}), ("documents : « Oui » n'existe plus", {"drive_acheteur": "Oui"}), ("documents : « Non » n'existe plus", {"drive_vendeur": "Non"}), ("documents invalide", {"drive_acheteur": "Peut-être"}), ("documents non texte", {"drive_vendeur": ["Complet"]}), ("facture : « Non » n'existe plus", {"facture_com": "Non"}), ("facture invalide", {"facture_inter": "Fait"}), ("facture non texte", {"facture_presta": True}), ("date cashsentinel invalide", {"date_cashsentinel": "04/12/2026"}), ("frais négatifs", {"frais_cashsentinel": -5}), ("frais texte", {"frais_cashsentinel": "abc"}), ("frais NaN", {"frais_cashsentinel": "nan"}), ("date invalide", {"date_encaissement": "31/12/2026"}),
                     ("date impossible", {"date_encaissement": "2026-02-31"}), ("date non texte", {"date_encaissement": 20261203}), ("montant négatif", {"montant_cashsentinel": -1}),
                     ("montant texte", {"montant_cashsentinel": "abc"}), ("montant NaN", {"montant_cashsentinel": "nan"}), ("montant infini", {"montant_cashsentinel": "inf"}),
                     ("montant énorme", {"montant_cashsentinel": 1e12}), ("texte trop long", {"manquant_vendeur": "x" * 2001}), ("texte non chaîne", {"manquant_vendeur": 5}),
                     ("champ inconnu", {"client": "Pirate"}), ("champ dossier non modifiable", {"frais_inter": 1})]:
    r = adm.put(U, json=payload); v(f"refusé : {nom}", r.status_code == 400, (r.status_code, r.get_json()))
v("dossier inexistant -> 404", adm.put("/api/suivi-ventes/99999", json={"facture_com": "Oui"}).status_code == 404)
liste = "Carte grise\nContrôle technique\nPièce d'identité\n" + "x" * 100
r = adm.put(U, json={"manquant_vendeur": liste, "manquant_acheteur": "y" * 2000}); j = r.get_json()
v("« Manquant » : liste sur plusieurs lignes conservée telle quelle", r.status_code == 200 and j["manquant_vendeur"] == liste.strip() and j["manquant_vendeur"].count("\n") == 3, j)
v("« Manquant » : 2000 caractères acceptés", len(j["manquant_acheteur"]) == 2000)
v("« Manquant » relu à l'identique", ligne_suivi(did)["manquant_vendeur"] == liste.strip())
adm.put(U, json={"manquant_vendeur": "", "manquant_acheteur": ""})
v("corps vide accepté sans effet", adm.put(U, json={}).status_code == 200)
v("injection SQL dans un texte : stocké tel quel, base intacte", adm.put(U, json={"manquant_vendeur": "'); DROP TABLE dossiers;--"}).status_code == 200)
with app.app_context():
    db = server.get_db()
    v("table dossiers toujours là", db.execute("select count(*) from dossiers").fetchone()[0] >= 1)
    v("le dossier du commercial n'a PAS été modifié par le suivi", dict(db.execute("select client,voiture,plaque,frais_intermediation from dossiers where id=?", (did,)).fetchone()) == {"client": "M. Pautrot", "voiture": "Citroën DS3", "plaque": "EL-429-XZ", "frais_intermediation": 590})

# synchronisation : le dossier modifié par le commercial se reflète tout seul
r = com.put(f"/api/dossiers/{did}", json={"client": "M. Pautrot", "voiture": "Citroën DS3 Crossback", "plaque": "EL-429-XZ", "frais_intermediation": 890, "moyen_paiement": "Lien de paiement", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 8000})
v("le commercial modifie son dossier", r.status_code == 200, r.get_json())
l = [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] == did][0]
v("le tableau suit la modification (voiture, frais, total, moyen)", (l["voiture"], l["frais_inter"], l["montant_total_ttc"], l["moyen_paiement"]) == ("Citroën DS3 Crossback", 890, 890, "Lien de paiement"), l)
adm.put(U, json={"montant_cashsentinel": 0.1}); adm.put(U, json={"montant_cashsentinel": 0.2})
l2 = [x for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"] if x["dossier_id"] == did][0]
v("total sans artefact de virgule flottante (890 + 0,2 = 890,2)", l2["montant_total_ttc"] == 890.2, l2["montant_total_ttc"])
adm.put(U, json={"montant_cashsentinel": ""})
v("les colonnes saisies sont conservées", l["facture_com"] == "Oui" and l["facture_inter"] == "Oui")

# suppression du dossier -> plus de ligne de suivi
r = com.delete(f"/api/dossiers/{did}"); v("le commercial supprime son dossier", r.status_code == 200)
with app.app_context():
    v("ligne de suivi supprimée avec le dossier", server.get_db().execute("select count(*) from suivi_ventes where dossier_id=?", (did,)).fetchone()[0] == 0)
v("plus dans le tableau", all(x["dossier_id"] != did for e in adm.get("/api/suivi-ventes").get_json() for c in e["commerciaux"] for x in c["lignes"]))

# l'admin peut aussi supprimer un dossier qui a une ligne de suivi (clé étrangère, retrocommission...)
r = adm.post("/api/dossiers", json={"client": "X", "voiture": "Y", "plaque": "ZZ-000-ZZ", "commercial_id": c1["id"], "frais_intermediation": 500, "moyen_paiement": "CB", "garantie_achat": 0, "garantie_prix_vendu": 0, "mandat_total": 5000}); d2 = r.get_json().get("id")
adm.put(f"/api/suivi-ventes/{d2}", json={"facture_com": "Oui"})
v("l'admin crée un dossier", r.status_code == 201, r.get_json())
v("l'admin supprime un dossier suivi", adm.delete(f"/api/dossiers/{d2}").status_code == 200)

# commercial inactif sans dossier : masqué ; avec dossier : visible
with app.app_context():
    db = server.get_db(); db.execute("update commerciaux set actif=0 where id=?", (autre["id"],)); db.commit()
    nb_dossiers_autre = db.execute("select count(*) from dossiers where commercial_id=?", (autre["id"],)).fetchone()[0]
d = adm.get("/api/suivi-ventes").get_json()
present = any(c["id"] == autre["id"] for e in d for c in e["commerciaux"])
v("commercial inactif : visible seulement s'il a des dossiers", present == (nb_dossiers_autre > 0), (present, nb_dossiers_autre))
v("les commerciaux sont groupés dans la bonne entreprise", all(c["id"] in [x["id"] for x in [dict(r) for r in coms if r["entreprise_id"] == e["id"]]] for e in d for c in e["commerciaux"] if c["actif"]))

# conversion automatique des anciennes valeurs Oui / Non (base déjà utilisée avant ce changement)
with app.app_context():
    db = server.get_db()
    db.execute("DELETE FROM suivi_ventes")
    for i, (a, b, c) in enumerate([("Oui", "Non", "Oui"), ("Non", "", "Non"), ("", "Oui", ""), ("Complet", "Incomplet", "Non")], start=1):
        db.execute("INSERT INTO suivi_ventes (dossier_id, drive_acheteur, drive_vendeur, cashsentinel) VALUES (?,?,?,?)", (1000 + i, a, b, c))
    db.commit()
    server.migrer_db(db)
    got = [tuple(r) for r in db.execute("SELECT drive_acheteur, drive_vendeur, cashsentinel FROM suivi_ventes ORDER BY dossier_id")]
    v("migration : Oui -> Complet, Non -> Incomplet sur les colonnes documents", got[0][:2] == ("Complet", "Incomplet") and got[1][0] == "Incomplet" and got[2][1] == "Complet", got)
    v("migration : vides et valeurs déjà converties inchangés", got[1][1] == "" and got[2][0] == "" and got[3][:2] == ("Complet", "Incomplet"), got)
    server.migrer_db(db)
    v("migration idempotente", [tuple(r) for r in db.execute("SELECT drive_acheteur, drive_vendeur, cashsentinel FROM suivi_ventes ORDER BY dossier_id")] == got)
    db.execute("DELETE FROM suivi_ventes"); db.commit()

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
