import os, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_charges_")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server
app = server.app
n = 0; echecs = []
def v(nom, cond, detail=""):
    global n
    n += 1
    if not cond:
        echecs.append(nom); print("ECHEC", nom, detail)

# Comme en production : des charges de novembre sont déjà en base, et le premier passage a lieu en décembre.
mois = {"courant": "2026-12"}
server.mois_courant_str = lambda: mois["courant"]

with app.app_context():
    server.init_db()
    db = server.get_db()
    from werkzeug.security import generate_password_hash as h
    e1, e2 = [r["id"] for r in db.execute("select id from entreprises order by id")][:2]
    db.execute("insert or replace into utilisateurs (identifiant,password_hash,role) values (?,?,?)", ("t_admin", h("x-test-1234", method="pbkdf2:sha256"), "admin"))
    for ent, m, nom, montant, rec in ((e1, "2026-09", "Ancienne", 999, 1), (e1, "2026-11", "Loyer", 5100, 1), (e1, "2026-11", "Camera", 193.95, 1),
                                      (e2, "2026-11", "Loyer", 1323, 1), (e1, "2026-11", "Reparation", 400, 0)):
        db.execute("insert into charges_fixes (entreprise_id, mois, nom, montant, recurrente) values (?,?,?,?,?)", (ent, m, nom, montant, rec))
    db.commit()
adm = app.test_client()
assert adm.post("/api/login", json={"identifiant": "t_admin", "mot_de_passe": "x-test-1234"}).status_code == 200

def creer(ent, nom, montant, **plus):
    r = adm.post("/api/charges-fixes", json={"entreprise_id": ent, "nom": nom, "montant": montant, **plus})
    assert r.status_code == 201, r.get_json()
    return r.get_json()
def du_mois(m):
    return [(c["entreprise_id"], c["nom"], c["montant"]) for c in sorted(adm.get("/api/charges-fixes").get_json(), key=lambda c: c["id"]) if c["mois"] == m]
def ligne(m, nom):
    return [c for c in adm.get("/api/charges-fixes").get_json() if c["mois"] == m and c["nom"] == nom][0]

novembre = [(e1, "Loyer", 5100), (e1, "Camera", 193.95), (e2, "Loyer", 1323), (e1, "Reparation", 400)]
mois["courant"] = "2026-12"
attendu = [(e1, "Loyer", 5100), (e1, "Camera", 193.95), (e2, "Loyer", 1323)]
v("décembre reprend les charges mensuelles, sans la ponctuelle", du_mois("2026-12") == attendu, du_mois("2026-12"))
v("un deuxième affichage ne duplique rien", du_mois("2026-12") == attendu)
v("novembre reste intact", du_mois("2026-11") == novembre, du_mois("2026-11"))
v("la charge de septembre ne revient pas", all(x[1] != "Ancienne" for x in du_mois("2026-12")) and du_mois("2026-10") == [])
v("un mois passé reste non modifiable", adm.put(f"/api/charges-fixes/{ligne('2026-11', 'Loyer')['id']}", json={"montant": 1}).status_code == 400)
mensuelle = creer(e2, "Internet", 40)
ponctuelle = creer(e2, "Depannage", 60, recurrente=False)
v("une nouvelle charge est mensuelle par défaut", mensuelle["recurrente"] is True)
v("« une seule fois » enregistré", ponctuelle["recurrente"] is False)

# modification et suppression en décembre : valent pour la suite
adm.put(f"/api/charges-fixes/{ligne('2026-12', 'Loyer')['id']}", json={"montant": 5300})
adm.delete(f"/api/charges-fixes/{ligne('2026-12', 'Camera')['id']}")
v("la charge supprimée ne réapparaît pas dans le mois", [x[1] for x in du_mois("2026-12")] == ["Loyer", "Loyer", "Internet", "Depannage"], du_mois("2026-12"))
mois["courant"] = "2027-01"
v("janvier (changement d'année) : nouveau montant, sans la supprimée", du_mois("2027-01") == [(e1, "Loyer", 5300), (e2, "Loyer", 1323), (e2, "Internet", 40)], du_mois("2027-01"))

# décocher arrête le report après le mois en cours
r = adm.put(f"/api/charges-fixes/{[c for c in adm.get('/api/charges-fixes').get_json() if c['mois']=='2027-01' and c['entreprise_id']==e2 and c['nom']=='Loyer'][0]['id']}", json={"recurrente": False})
v("décocher : la charge reste sur le mois", r.status_code == 200 and r.get_json()["recurrente"] is False and len(du_mois("2027-01")) == 3)

# personne n'ouvre l'appli en février : rattrapage mois par mois
mois["courant"] = "2027-03"
v("mars : rattrapé", du_mois("2027-03") == [(e1, "Loyer", 5300), (e2, "Internet", 40)], du_mois("2027-03"))
v("février : généré aussi", du_mois("2027-02") == [(e1, "Loyer", 5300), (e2, "Internet", 40)])

# tout supprimer : rien ne revient
for c in [c for c in adm.get("/api/charges-fixes").get_json() if c["mois"] == "2027-03"]:
    adm.delete(f"/api/charges-fixes/{c['id']}")
v("mois vidé : reste vide", du_mois("2027-03") == [])
mois["courant"] = "2027-04"
v("mois suivant un mois vidé : vide", du_mois("2027-04") == [])

# le journal note le changement de report en clair
import json
with app.app_context():
    details = [json.loads(r["detail"]).get("lignes", []) for r in server.get_db().execute("select detail from journal_activite where detail is not null and detail != ''")]
v("journal : « Chaque mois » en Oui/Non", any(["Chaque mois", "Oui", "Non"] in d for d in details), details[-6:])

# --- sans TVA
mois["courant"] = "2027-05"
emprunt = creer(e1, "Emprunt", 1437.42, sans_tva=True)
logiciel = creer(e1, "Logiciel", 120)
v("sans TVA : le montant compte en entier", emprunt["sans_tva"] is True and emprunt["montant_ht"] == 1437.42, emprunt)
v("par défaut, la TVA est retirée", logiciel["sans_tva"] is False and abs(logiciel["montant_ht"] - 100) < 1e-9, logiciel)
mois["courant"] = "2027-06"
v("sans TVA conservé au report", ligne("2027-06", "Emprunt")["sans_tva"] is True and ligne("2027-06", "Emprunt")["montant_ht"] == 1437.42 and ligne("2027-06", "Logiciel")["sans_tva"] is False)
r = adm.put(f"/api/charges-fixes/{ligne('2027-06', 'Emprunt')['id']}", json={"montant": 1500})
v("modifier le montant ne décoche pas sans TVA", r.get_json()["sans_tva"] is True and r.get_json()["montant_ht"] == 1500, r.get_json())
r = adm.put(f"/api/charges-fixes/{ligne('2027-06', 'Logiciel')['id']}", json={"sans_tva": True})
v("cocher sans TVA sur une charge existante", r.get_json()["montant_ht"] == 120, r.get_json())
v("le mois précédent garde son calcul", ligne("2027-05", "Logiciel")["sans_tva"] is False)

# --- base déjà migrée une première fois (sans la colonne sans_tva) : ajoutée sans rien perdre
with app.app_context():
    db = server.get_db()
    db.execute("ALTER TABLE charges_fixes RENAME COLUMN sans_tva TO ancienne_colonne"); db.commit()
    avant = db.execute("select count(*) c, sum(montant) s from charges_fixes").fetchone()
    server.migrer_db(db); db.commit()
    apres = db.execute("select count(*) c, sum(montant) s, sum(sans_tva) t from charges_fixes").fetchone()
    v("migration : colonne ajoutée, décochée, rien de perdu", (apres["c"], apres["s"], apres["t"]) == (avant["c"], avant["s"], 0))

print(f"{n - len(echecs)}/{n} vérifications OK")
sys.exit(1 if echecs else 0)
