import os, sys, tempfile, sqlite3
from datetime import date, timedelta
DATA = tempfile.mkdtemp(prefix="hse_mandats_")
os.environ["DATA_DIR"] = DATA
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from werkzeug.security import generate_password_hash as h
HASH = h("x-test-1234", method="pbkdf2:sha256")

# --- base « ancienne » comme en production : table utilisateurs SANS la colonne acces_mandats
db0 = sqlite3.connect(os.path.join(DATA, "app.db"))
db0.executescript("""
CREATE TABLE utilisateurs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, identifiant TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'admin_secondaire', 'commercial', 'animateur')),
    commercial_id INTEGER REFERENCES commerciaux(id), nom TEXT, kpi_order TEXT, kpi_reduits TEXT);
CREATE TABLE entreprises (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT NOT NULL, couleur TEXT NOT NULL, objectif_ca_ht_brut REAL);
INSERT INTO entreprises (nom, couleur) VALUES ('Existante', '#000000');
""")
db0.executemany("INSERT INTO utilisateurs (identifiant,password_hash,role,nom) VALUES (?,?,?,?)",
                [("admin", HASH, "admin", None), ("Emy", HASH, "admin_secondaire", "Emy"), ("Autre", HASH, "admin_secondaire", "Autre"), ("alex", HASH, "animateur", "Alex")])
db0.commit(); db0.close()

import server
app = server.app
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond: echecs.append(nom); print("ECHEC", nom, detail)

with app.app_context():
    server.init_db()
    db = server.get_db()
    cols = [r[1] for r in db.execute("pragma table_info(utilisateurs)")]
    v("migration : la colonne acces_mandats a été ajoutée à une base ancienne", "acces_mandats" in cols)
    v("migration : tous les comptes existants gardent l'accès (1)", [r[0] for r in db.execute("select acces_mandats from utilisateurs")] == [1, 1, 1, 1])
    v("migration : les comptes existants sont intacts", [r[0] for r in db.execute("select identifiant from utilisateurs order by id")] == ["admin", "Emy", "Autre", "alex"])
    server.init_db()  # deuxième démarrage : idempotent
    v("migration idempotente (relancer ne change rien)", [r[0] for r in db.execute("select acces_mandats from utilisateurs")] == [1, 1, 1, 1])
    ent = db.execute("insert into entreprises (nom,couleur) values ('Agence','#fff')").lastrowid
    com1 = db.execute("insert into commerciaux (nom,entreprise_id,taux) values ('Awa',?,0.1)", (ent,)).lastrowid
    db.execute("insert into utilisateurs (identifiant,password_hash,role,commercial_id) values ('awa',?,'commercial',?)", (HASH, com1))
    ancien = (date.today() - timedelta(days=20)).isoformat()
    db.commit()

def cli(ident):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": "x-test-1234"}); assert r.status_code == 200, (ident, r.status_code, r.get_json()); return c
adm, emy, autre, anim, awa = cli("admin"), cli("Emy"), cli("Autre"), cli("alex"), cli("awa")

# mandats à rappeler (vieux) créés via l'API par l'admin
with app.app_context():
    com_id = server.get_db().execute("select id from commerciaux limit 1").fetchone()[0]
ids = []
for modele in ("Clio", "208", "C3"):
    r = adm.post("/api/mandats", json={"marque": "Renault", "modele": modele, "commercial_id": com_id, "prix_affiche": 5000, "date_entree_stock": (date.today() - timedelta(days=20)).isoformat()})
    v(f"l'admin crée le mandat {modele}", r.status_code == 201, r.get_json()); ids.append((r.get_json() or {}).get("id"))
with app.app_context():
    server.get_db().execute("update mandats set date_entree_stock=?, date_dernier_appel=?", (((date.today() - timedelta(days=20)).isoformat(),) * 2)); server.get_db().commit()

# --- AVANT : Emy a l'accès comme tout le monde
v("avant : Emy voit les mandats", len(emy.get("/api/mandats").get_json()) == 3)
me = emy.get("/api/me").get_json(); v("avant : /api/me indique acces_mandats = true", me.get("acces_mandats") is True, me)
with app.app_context():
    db = server.get_db(); emy_row = db.execute("select * from utilisateurs where identifiant='Emy'").fetchone()
    v("avant : 3 mandats à rappeler pour Emy", len(server.mandats_a_rappeler_pour(db, emy_row, date.today())) == 3)
    v("avant : un rappel push serait envoyé à Emy", server.payload_rappels(db, emy_row, date.today()) is not None)
    emy_id = emy_row["id"]; autre_id = db.execute("select id from utilisateurs where identifiant='Autre'").fetchone()[0]
    awa_id = db.execute("select id from utilisateurs where identifiant='awa'").fetchone()[0]; adm_id = db.execute("select id from utilisateurs where identifiant='admin'").fetchone()[0]

U = f"/api/admins-secondaires/{emy_id}"
# --- droits du réglage
v("anonyme refusé", app.test_client().put(U, json={"acces_mandats": False}).status_code == 401)
v("admin secondaire ne peut pas régler (Emy sur elle-même)", emy.put(U, json={"acces_mandats": False}).status_code == 403)
v("admin secondaire ne peut pas régler un autre compte", autre.put(U, json={"acces_mandats": False}).status_code == 403)
v("animateur refusé", anim.put(U, json={"acces_mandats": False}).status_code == 403)
v("commercial refusé", awa.put(U, json={"acces_mandats": False}).status_code == 403)
v("rien n'a changé après ces refus", len(emy.get("/api/mandats").get_json()) == 3)
for nom, corps in [("valeur texte", {"acces_mandats": "non"}), ("valeur 0", {"acces_mandats": 0}), ("absent", {}), ("null", {"acces_mandats": None})]:
    v(f"valeur invalide refusée : {nom}", adm.put(U, json=corps).status_code == 400)
v("compte inexistant -> 404", adm.put("/api/admins-secondaires/99999", json={"acces_mandats": False}).status_code == 404)
v("un commercial n'est pas un admin secondaire -> 404", adm.put(f"/api/admins-secondaires/{awa_id}", json={"acces_mandats": False}).status_code == 404)
v("l'admin principal ne peut pas être modifié par cette route -> 404", adm.put(f"/api/admins-secondaires/{adm_id}", json={"acces_mandats": False}).status_code == 404)

# --- ON RETIRE L'ACCÈS À EMY
r = adm.put(U, json={"acces_mandats": False}); v("l'admin principal retire l'accès à Emy", r.status_code == 200 and r.get_json()["acces_mandats"] is False and r.get_json()["identifiant"] == "Emy", r.get_json())
liste = {c["identifiant"]: c["acces_mandats"] for c in adm.get("/api/admins-secondaires").get_json()}
v("la liste reflète : Emy sans accès, l'autre compte avec accès", liste == {"Emy": False, "Autre": True}, liste)
v("effet immédiat, sans reconnexion : la liste des mandats est vide pour Emy", emy.get("/api/mandats").get_json() == [])
v("/api/me indique acces_mandats = false", emy.get("/api/me").get_json().get("acces_mandats") is False)
v("Emy ne peut plus créer de mandat", emy.post("/api/mandats", json={"marque": "X", "modele": "Y", "commercial_id": com_id, "prix_affiche": 1}).status_code == 403)
v("Emy ne peut plus modifier un mandat", emy.put(f"/api/mandats/{ids[0]}", json={"marque": "X", "modele": "Y", "commercial_id": com_id, "prix_affiche": 1}).status_code == 403)
v("Emy ne peut plus supprimer un mandat", emy.delete(f"/api/mandats/{ids[0]}").status_code == 403)
v("Emy ne peut plus relancer un mandat", emy.post(f"/api/mandats/{ids[0]}/relance").status_code == 403)
v("Emy ne peut plus transformer un mandat en dossier", emy.post(f"/api/mandats/{ids[0]}/vendu", json={}).status_code == 403)
v("aucun mandat n'a été touché par ces tentatives", len(adm.get("/api/mandats").get_json()) == 3)
with app.app_context():
    db = server.get_db(); emy_row = db.execute("select * from utilisateurs where id=?", (emy_id,)).fetchone()
    v("plus de mandat à rappeler pour Emy (pastille à 0)", server.mandats_a_rappeler_pour(db, emy_row, date.today()) == [])
    v("plus de rappel push du matin pour Emy", server.payload_rappels(db, emy_row, date.today()) is None)
    v("plus de chiffre sur l'icône de l'appli pour Emy", server.compter_a_traiter(db, emy_row, date.today()) == 0)
    v("les droits ne dépendent que de ce réglage : Emy reste admin secondaire", emy_row["role"] == "admin_secondaire")
v("Emy a toujours accès au reste : dossiers", emy.get("/api/dossiers").status_code == 200)
v("Emy a toujours accès au reste : suivi ventes", emy.get("/api/suivi-ventes").status_code == 200)
v("Emy a toujours accès au reste : charges fixes (écriture)", emy.get("/api/charges-fixes").status_code == 200)
v("Emy a toujours accès au reste : recherches clients", emy.get("/api/recherches-clients").status_code == 200)
v("Emy a toujours accès au reste : notifications (liste vide)", emy.get("/api/notifications").get_json() == [])

# --- les autres comptes ne sont pas touchés
v("l'autre admin secondaire voit toujours les mandats", len(autre.get("/api/mandats").get_json()) == 3)
v("l'admin principal voit toujours les mandats", len(adm.get("/api/mandats").get_json()) == 3)
v("l'animateur voit toujours les mandats", len(anim.get("/api/mandats").get_json()) == 3)
v("le commercial voit toujours ses mandats", len(awa.get("/api/mandats").get_json()) == 3)
with app.app_context():
    db = server.get_db(); a = db.execute("select * from utilisateurs where id=?", (autre_id,)).fetchone()
    v("l'autre admin secondaire garde ses rappels", len(server.mandats_a_rappeler_pour(db, a, date.today())) == 3)
    w = db.execute("select * from utilisateurs where id=?", (awa_id,)).fetchone()
    v("le commercial garde ses rappels", len(server.mandats_a_rappeler_pour(db, w, date.today())) == 3)

# --- on peut aussi rendre l'accès
r = adm.put(U, json={"acces_mandats": True}); v("l'accès peut être rendu", r.status_code == 200 and r.get_json()["acces_mandats"] is True)
v("après : Emy revoit les mandats", len(emy.get("/api/mandats").get_json()) == 3)
with app.app_context():
    db = server.get_db(); emy_row = db.execute("select * from utilisateurs where id=?", (emy_id,)).fetchone()
    v("après : Emy retrouve ses rappels", len(server.mandats_a_rappeler_pour(db, emy_row, date.today())) == 3)
adm.put(U, json={"acces_mandats": False})

# --- un nouveau compte admin secondaire est créé avec l'accès par défaut
r = adm.post("/api/admins-secondaires", json={"nom": "Nouveau", "identifiant": "nouveau.compte", "mot_de_passe": "Jetable-test-2026"})
v("un compte créé ensuite a l'accès par défaut", r.status_code == 201 and r.get_json()["acces_mandats"] is True, r.get_json())

# --- la poussée du matin : Emy exclue (envoi simulé)
envoyes = []
server.envoyer_a_utilisateur = lambda db, uid, payload: envoyes.append(uid) or 1
with app.app_context():
    db = server.get_db()
    for uid in (emy_id, autre_id):
        db.execute("INSERT OR REPLACE INTO push_abonnements (utilisateur_id, endpoint, p256dh, auth, cree_le) VALUES (?,?,?,?,?)", (uid, f"https://fcm.googleapis.com/x/{uid}", "p", "a", "2026-12-12 08:00:00"))
    db.commit()
    from datetime import datetime
    class Maintenant(datetime): pass
    quand = datetime.now().replace(hour=8, minute=45, second=0, microsecond=0)
    while quand.weekday() == 6: quand += timedelta(days=1)
    if server.webpush is not None:
        server.envoyer_rappels_du_matin(db, quand)
        v("rappel du matin : envoyé à l'autre admin secondaire, PAS à Emy", autre_id in envoyes and emy_id not in envoyes, envoyes)
    else:
        v("(pywebpush absent : envoi du matin non testé ici)", True)

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
