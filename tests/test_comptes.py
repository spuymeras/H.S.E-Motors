import os, sys, tempfile, sqlite3
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_comptes_")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server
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
    server.init_db(); db = server.get_db()
    c1 = db.execute("select id from commerciaux where actif=1 order by id").fetchone()["id"]
    for ident, role, cid, nom in (("t_admin", "admin", None, None), ("t_com", "commercial", c1, "Awa"), ("t_anim", "animateur", None, "Alex")):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id,nom) values (?,?,?,?,?)", (ident, h(MDP, method="pbkdf2:sha256"), role, cid, nom))
    db.commit()
def login(ident, mdp=MDP):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": mdp}); return c, r
def cli(ident):
    c, r = login(ident); assert r.status_code == 200, (ident, r.status_code); return c
anon = app.test_client(); adm, com, anim = cli("t_admin"), cli("t_com"), cli("t_anim")

# --- création d'un compte admin secondaire
for corps, attendu in (({}, 400), ({"nom": "Emy", "identifiant": "emy", "mot_de_passe": "court"}, 400), ({"nom": "Emy", "identifiant": "e m", "mot_de_passe": "Mdp-Long-1234"}, 400), ({"nom": "Emy", "identifiant": "em", "mot_de_passe": "Mdp-Long-1234"}, 400)):
    v(f"création refusée : {corps}", adm.post("/api/admins-secondaires", json=corps).status_code == attendu)
r = adm.post("/api/admins-secondaires", json={"nom": "Emy", "identifiant": "emy", "mot_de_passe": "Mdp-Long-1234"}); emy_id = r.get_json()["id"]
v("création d'un compte admin secondaire", r.status_code == 201 and r.get_json()["acces_mandats"] is True)
v("identifiant déjà pris (même en majuscules) : refusé", adm.post("/api/admins-secondaires", json={"nom": "X", "identifiant": "EMY", "mot_de_passe": "Mdp-Long-1234"}).status_code == 400)
emy, rr = login("emy", "Mdp-Long-1234")
v("le nouveau compte peut se connecter", rr.status_code == 200 and rr.get_json()["role"] == "admin_secondaire")

# --- droits : seul l'admin principal gère les comptes
for nom, c in (("admin secondaire", emy), ("commercial", com), ("animateur", anim)):
    v(f"{nom} : ne peut ni lister, ni créer, ni modifier, ni supprimer", c.get("/api/admins-secondaires").status_code == 403 and c.post("/api/admins-secondaires", json={"nom": "Z", "identifiant": "zzz", "mot_de_passe": "Mdp-Long-1234"}).status_code == 403 and c.put(f"/api/admins-secondaires/{emy_id}", json={"acces_mandats": False}).status_code == 403 and c.delete(f"/api/admins-secondaires/{emy_id}").status_code == 403)
v("anonyme : 401", anon.get("/api/admins-secondaires").status_code == 401 and anon.delete(f"/api/admins-secondaires/{emy_id}").status_code == 401)

# --- accès au suivi mandat
v("avant : Emy voit les mandats (200)", emy.get("/api/mandats").status_code == 200)
v("valeur non booléenne refusée", adm.put(f"/api/admins-secondaires/{emy_id}", json={"acces_mandats": "non"}).status_code == 400)
r = adm.put(f"/api/admins-secondaires/{emy_id}", json={"acces_mandats": False})
v("retrait de l'accès", r.status_code == 200 and r.get_json()["acces_mandats"] is False)
v("sans accès : liste de mandats vide, écriture refusée (403)", emy.get("/api/mandats").get_json() == [] and emy.post("/api/mandats", json={"marque": "X", "commercial_id": c1, "prix_affiche": 1, "date_entree_stock": "2026-12-01"}).status_code == 403)
v("sans accès : toujours connectée, le reste fonctionne", emy.get("/api/me").status_code == 200 and emy.get("/api/dossiers").status_code == 200)
adm.put(f"/api/admins-secondaires/{emy_id}", json={"acces_mandats": True})
v("accès rétabli", emy.post("/api/mandats", json={"marque": "Kia", "modele": "Rio", "commercial_id": c1, "prix_affiche": 1000, "date_entree_stock": "2026-12-01"}).status_code == 201)

# --- renommer son compte
v("admin : change son nom affiché", adm.put("/api/mon-nom", json={"nom": "  Steven   Puymeras "}).get_json()["nom"] == "Steven Puymeras")
v("... visible dans /api/me", adm.get("/api/me").get_json()["nom"] == "Steven Puymeras")
v("nom vide refusé", adm.put("/api/mon-nom", json={"nom": "   "}).status_code == 400)
v("nom de plus de 60 caractères refusé", adm.put("/api/mon-nom", json={"nom": "A" * 61}).status_code == 400)
v("admin secondaire : peut aussi", emy.put("/api/mon-nom", json={"nom": "Emy D."}).status_code == 200)
v("commercial et animateur : refusé (403)", com.put("/api/mon-nom", json={"nom": "Pirate"}).status_code == 403 and anim.put("/api/mon-nom", json={"nom": "Pirate"}).status_code == 403)
v("anonyme : 401", anon.put("/api/mon-nom", json={"nom": "X"}).status_code == 401)

# --- mot de passe
v("mauvais mot de passe actuel : refusé", emy.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": "faux", "nouveau_mot_de_passe": "Nouveau-1234"}).status_code == 400)
v("nouveau mot de passe trop court : refusé", emy.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": "Mdp-Long-1234", "nouveau_mot_de_passe": "abc"}).status_code == 400)
v("commercial : refusé (403)", com.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": MDP, "nouveau_mot_de_passe": "Nouveau-1234"}).status_code == 403)
v("changement réussi", emy.put("/api/mon-mot-de-passe", json={"mot_de_passe_actuel": "Mdp-Long-1234", "nouveau_mot_de_passe": "Nouveau-1234"}).status_code == 200)
v("l'ancien mot de passe ne marche plus, le nouveau oui", login("emy", "Mdp-Long-1234")[1].status_code == 401 and login("emy", "Nouveau-1234")[1].status_code == 200)

# --- retrait d'un compte
v("suppression du compte", adm.delete(f"/api/admins-secondaires/{emy_id}").status_code == 200)
v("sa session ouverte cesse aussitôt de fonctionner (401)", emy.get("/api/me").status_code == 401)
v("il ne peut plus se reconnecter", login("emy", "Nouveau-1234")[1].status_code == 401)
v("suppression d'un compte inexistant : 404", adm.delete(f"/api/admins-secondaires/{emy_id}").status_code == 404)

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
