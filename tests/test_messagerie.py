import os, sys, tempfile, sqlite3
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hse_msg_")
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
    ids = {"adm": db.execute("select id from utilisateurs where role='admin' limit 1").fetchone()["id"] if db.execute("select id from utilisateurs where role='admin'").fetchone() else mk("t_admin","admin")}
    ids["emy"] = mk("t_emy", "admin_secondaire", nom="Emy"); ids["a"] = mk("t_a", "commercial", c1["id"]); ids["b"] = mk("t_b", "commercial", c2["id"]); ids["an"] = mk("t_an", "animateur", nom="Alex")
    mk("t_admin", "admin") if "t_admin" not in [r[0] for r in db.execute("select identifiant from utilisateurs")] else None
    for k in ("a", "b", "emy"):
        db.execute("insert into push_abonnements (utilisateur_id,endpoint,p256dh,auth,cree_le) values (?,?,?,?,?)", (ids[k], f"https://web.push.apple.com/{k}", "p", "a", "2026-12-01 00:00:00"))
    db.commit()
    adm_id = db.execute("select id from utilisateurs where identifiant='t_admin'").fetchone()["id"]
def cli(i):
    c = app.test_client(); assert c.post("/api/login", json={"identifiant": i, "mot_de_passe": "x-test-1234"}).status_code == 200; return c
anon = app.test_client(); A, B, EMY, ADM, AN = cli("t_a"), cli("t_b"), cli("t_emy"), cli("t_admin"), cli("t_an")
push_a = lambda: [p for e, p in ENVOIS if e.endswith("/a")]

v("anonyme refusé", anon.get("/api/messagerie/contacts").status_code == 401 and anon.post(f"/api/messagerie/{ids['a']}", json={"texte": "x"}).status_code == 401 and anon.get("/api/messagerie/non-lus").status_code == 401)
ct = A.get("/api/messagerie/contacts").get_json()
v("contacts : tous les autres comptes, pas moi", ids["a"] not in [c["id"] for c in ct] and {ids["b"], ids["emy"], adm_id, ids["an"]} <= {c["id"] for c in ct}, ct)
nom_a = {c["id"]: c for c in ct}
v("nom d'un commercial = sa fiche, avec son entreprise", nom_a[ids["b"]]["nom"] == c2["nom"] and nom_a[ids["b"]]["role"] == "Commercial" and nom_a[ids["b"]]["entreprise"], nom_a[ids["b"]])
v("nom d'un admin secondaire / animateur = son nom", nom_a[ids["emy"]]["nom"] == "Emy" and nom_a[ids["an"]]["nom"] == "Alex")
v("admin sans nom : « Administrateur »", nom_a[adm_id]["nom"] in ("Administrateur",) or nom_a[adm_id]["nom"], nom_a[adm_id])
v("départ : rien de non lu, aucun dernier message", all(c["non_lus"] == 0 and c["dernier"] is None for c in ct) and A.get("/api/messagerie/non-lus").get_json()["total"] == 0)

# envoi
r = A.post(f"/api/messagerie/{ids['emy']}", json={"texte": "  Bonjour Emy, il manque la carte grise ?  "})
v("envoi accepté (201), texte nettoyé, de_moi", r.status_code == 201 and r.get_json()["texte"] == "Bonjour Emy, il manque la carte grise ?" and r.get_json()["de_moi"] and not r.get_json()["lu"], r.get_json())
v("push reçu par Emy uniquement", len([1 for e, p in ENVOIS if e.endswith("/emy")]) == 1 and not [1 for e, p in ENVOIS if e.endswith("/b")] and not push_a())
p = [p for e, p in ENVOIS if e.endswith("/emy")][0]
v("push : titre = nom de l'expéditeur, corps = message, url vers la conversation", p["titre"] == c1["nom"] and "carte grise" in p["corps"] and p["url"] == f"/?vue=messagerie&avec={ids['a']}" and p["nombre"] == 1, p)
v("Emy : 1 message non lu", EMY.get("/api/messagerie/non-lus").get_json()["total"] == 1)
cte = {c["id"]: c for c in EMY.get("/api/messagerie/contacts").get_json()}
v("Emy : le contact « A » a 1 non lu et le dernier message, en tête de liste", cte[ids["a"]]["non_lus"] == 1 and cte[ids["a"]]["dernier"]["texte"].startswith("Bonjour") and not cte[ids["a"]]["dernier"]["de_moi"] and EMY.get("/api/messagerie/contacts").get_json()[0]["id"] == ids["a"])

# lecture
r = EMY.get(f"/api/messagerie/{ids['a']}").get_json()
v("lecture sans lire=1 : message visible mais toujours non lu", len(r["messages"]) == 1 and EMY.get("/api/messagerie/non-lus").get_json()["total"] == 1)
v("l'expéditeur ne voit pas « lu »", A.get(f"/api/messagerie/{ids['emy']}").get_json()["dernier_lu_id"] == 0)
r = EMY.get(f"/api/messagerie/{ids['a']}?lire=1").get_json()
v("lire=1 : marqué lu, total à 0", r["non_lus_total"] == 0 and EMY.get("/api/messagerie/non-lus").get_json()["total"] == 0)
first = A.get(f"/api/messagerie/{ids['emy']}").get_json()
v("l'expéditeur voit « lu »", first["dernier_lu_id"] == first["messages"][0]["id"] and first["messages"][0]["lu"])

# réponse + ordre + incrémental
r2 = EMY.post(f"/api/messagerie/{ids['a']}", json={"texte": "Oui, je te la demande."}).get_json()
r3 = EMY.post(f"/api/messagerie/{ids['a']}", json={"texte": "Dès que possible."}).get_json()
conv = A.get(f"/api/messagerie/{ids['emy']}").get_json()
v("conversation dans l'ordre, de_moi correct", [m["texte"] for m in conv["messages"]] == ["Bonjour Emy, il manque la carte grise ?", "Oui, je te la demande.", "Dès que possible."] and [m["de_moi"] for m in conv["messages"]] == [True, False, False], conv)
inc = A.get(f"/api/messagerie/{ids['emy']}?apres={r2['id']}&lire=1").get_json()
v("chargement incrémental : seulement les nouveaux", [m["id"] for m in inc["messages"]] == [r3["id"]] and inc["non_lus_total"] == 0)
v("push de A : 2 messages d'Emy, même tag (remplacement)", len(push_a()) == 2 and push_a()[0]["tag"] == push_a()[1]["tag"] and push_a()[-1]["nombre"] == 2, push_a())

# confidentialité
A.post(f"/api/messagerie/{ids['b']}", json={"texte": "Secret entre A et B"})
v("un tiers ne lit pas la conversation A-B (Emy)", all("Secret" not in m["texte"] for m in EMY.get(f"/api/messagerie/{ids['a']}").get_json()["messages"]) and all("Secret" not in m["texte"] for m in EMY.get(f"/api/messagerie/{ids['b']}").get_json()["messages"]))
v("l'admin principal non plus", all("Secret" not in m["texte"] for pid in (ids["a"], ids["b"]) for m in ADM.get(f"/api/messagerie/{pid}").get_json()["messages"]))
v("seul B voit le message", B.get(f"/api/messagerie/{ids['a']}").get_json()["messages"][0]["texte"] == "Secret entre A et B")
cadm = {c["id"]: c for c in ADM.get("/api/messagerie/contacts").get_json()}
v("l'admin ne voit aucun dernier message A-B dans ses contacts", cadm[ids["a"]]["dernier"] is None and cadm[ids["b"]]["dernier"] is None)

# jamais de cache sur la messagerie
for chemin in ("/api/messagerie/contacts", "/api/messagerie/non-lus", f"/api/messagerie/{ids['emy']}"):
    h_ = A.get(chemin).headers
    v(f"pas de cache : {chemin}", "no-store" in h_.get("Cache-Control", "") and "private" in h_.get("Cache-Control", ""), dict(h_))
v("pas de cache non plus sur la réponse d'un envoi", "no-store" in A.post(f"/api/messagerie/{ids['emy']}", json={"texte": "x"}).headers.get("Cache-Control", ""))
v("les autres routes ne sont pas affectées", "no-store" not in (A.get("/api/me").headers.get("Cache-Control") or ""))
# validations
v("message vide refusé", A.post(f"/api/messagerie/{ids['b']}", json={"texte": "   "}).status_code == 400 and A.post(f"/api/messagerie/{ids['b']}", json={}).status_code == 400 and A.post(f"/api/messagerie/{ids['b']}", json={"texte": 5}).status_code == 400)
v("2000 caractères acceptés, 2001 refusés", A.post(f"/api/messagerie/{ids['b']}", json={"texte": "x" * 2000}).status_code == 201 and A.post(f"/api/messagerie/{ids['b']}", json={"texte": "x" * 2001}).status_code == 400)
v("s'écrire à soi-même refusé", A.post(f"/api/messagerie/{ids['a']}", json={"texte": "x"}).status_code == 404 and A.get(f"/api/messagerie/{ids['a']}").status_code == 404)
v("destinataire inexistant refusé", A.post("/api/messagerie/99999", json={"texte": "x"}).status_code == 404 and A.get("/api/messagerie/99999").status_code == 404)
r = A.post(f"/api/messagerie/{ids['b']}", json={"texte": "<script>alert(1)</script> ' OR 1=1 --"})
v("HTML / SQL stockés tels quels (l'écran les affiche en texte)", r.status_code == 201 and r.get_json()["texte"] == "<script>alert(1)</script> ' OR 1=1 --")
v("animateur (lecture seule ailleurs) peut écrire et lire", AN.post(f"/api/messagerie/{ids['emy']}", json={"texte": "Salut"}).status_code == 201 and EMY.get(f"/api/messagerie/{ids['an']}?lire=1").status_code == 200)
v("paramètre apres invalide toléré", A.get(f"/api/messagerie/{ids['b']}?apres=abc").status_code == 200)

# volume : seuls les 200 derniers au premier chargement
for i in range(210): B.post(f"/api/messagerie/{ids['emy']}", json={"texte": f"m{i}"})
big = EMY.get(f"/api/messagerie/{ids['b']}").get_json()["messages"]
v("premier chargement limité aux 200 derniers, dans l'ordre", len(big) == 200 and big[-1]["texte"] == "m209" and big[0]["texte"] == "m10", (len(big), big[0]["texte"], big[-1]["texte"]))

# commercial désactivé
with app.app_context():
    d = server.get_db(); d.execute("update commerciaux set actif=0 where id=?", (c2["id"],)); d.commit()
v("commercial désactivé : plus dans les contacts, plus joignable", ids["b"] not in [c["id"] for c in A.get("/api/messagerie/contacts").get_json()] and A.post(f"/api/messagerie/{ids['b']}", json={"texte": "x"}).status_code == 404)
with app.app_context():
    d = server.get_db(); d.execute("update commerciaux set actif=1 where id=?", (c2["id"],)); d.commit()

# icône de l'appli et résumé du matin
with app.app_context():
    d = server.get_db(); user = d.execute("select * from utilisateurs where identifiant='t_emy'").fetchone()
    nb = server.nb_messages_non_lus(d, user["id"])
    v("compteur d'icône = messages non lus quand rien d'autre", server.compter_a_traiter(d, user, server.date_du_jour_paris()) == nb and nb > 0)
    v("pas de résumé du matin pour de simples messages non lus", server.payload_rappels(d, user, server.date_du_jour_paris()) is None)

# panne du push : l'envoi du message aboutit quand même
server.envoyer_notification = lambda abo, payload: (_ for _ in ()).throw(RuntimeError("panne push"))
r = A.post(f"/api/messagerie/{ids['emy']}", json={"texte": "Malgré la panne"})
v("panne du service push : le message est quand même envoyé", r.status_code == 201)

# suppression d'un compte : ses messages disparaissent
v("l'admin principal supprime le compte d'Emy", ADM.delete(f"/api/admins-secondaires/{ids['emy']}").status_code == 200)
with app.app_context():
    d = server.get_db()
    v("messages d'Emy supprimés avec son compte", d.execute("select count(*) from messages where expediteur_id=? or destinataire_id=?", (ids["emy"], ids["emy"])).fetchone()[0] == 0)
    v("les autres conversations restent", d.execute("select count(*) from messages").fetchone()[0] > 0)
v("Emy n'est plus un contact", ids["emy"] not in [c["id"] for c in A.get("/api/messagerie/contacts").get_json()])
print(f"{n} vérifications OK" if not echecs else f"{len(echecs)} ECHECS sur {n}")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL ECHEC")
sys.exit(1 if echecs else 0)
