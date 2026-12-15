import os, sys, tempfile, sqlite3, gzip, io, subprocess, fcntl
from datetime import datetime, timedelta
from pathlib import Path
DATA = tempfile.mkdtemp(prefix="hse_sauv_")
os.environ["DATA_DIR"] = DATA
RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)
import server, sauvegardes
from werkzeug.security import generate_password_hash as h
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
    c1 = db.execute("select id from commerciaux where actif=1 order by id").fetchone()["id"]
    for ident, role, cid in (("t_admin", "admin", None), ("t_sec", "admin_secondaire", None), ("t_com", "commercial", c1), ("t_anim", "animateur", None)):
        db.execute("insert or replace into utilisateurs (identifiant,password_hash,role,commercial_id) values (?,?,?,?)", (ident, h("x-test-1234", method="pbkdf2:sha256"), role, cid))
    db.commit()
def cli(ident):
    c = app.test_client(); r = c.post("/api/login", json={"identifiant": ident, "mot_de_passe": "x-test-1234"}); assert r.status_code == 200, (ident, r.status_code); return c
anon = app.test_client(); adm, sec, com, anim = cli("t_admin"), cli("t_sec"), cli("t_com"), cli("t_anim")
DB = server.DB_PATH
DOSSIER = Path(DATA) / "sauvegardes"
def nb(chemin, table):
    c = sqlite3.connect(chemin); r = c.execute(f"select count(*) from {table}").fetchone()[0]; c.close(); return r
def contenu_gz(chemin):
    t = tempfile.NamedTemporaryFile(suffix=".db", delete=False); t.write(gzip.open(chemin, "rb").read()); t.close(); return t.name

# --- création d'une sauvegarde
info = sauvegardes.creer(DB, DATA, "manuel")
v("la sauvegarde est créée, nommée et horodatée", sauvegardes.nom_valide(info["nom"]) and (DOSSIER / info["nom"]).exists() and info["genre"] == "manuel" and info["taille"] > 0)
copie = contenu_gz(DOSSIER / info["nom"])
v("la copie est une base SQLite intègre", sqlite3.connect(copie).execute("pragma integrity_check").fetchone()[0] == "ok")
v("la copie contient les mêmes données (dossiers, mandats, utilisateurs)", all(nb(copie, t) == nb(DB, t) for t in ("dossiers", "mandats", "utilisateurs", "commerciaux", "entreprises")))
v("aucun fichier temporaire ne traîne", [p.name for p in DOSSIER.iterdir() if p.name.startswith(".copie-") or p.name.endswith(".partiel")] == [])

# --- une base illisible : échec propre, rien de laissé
faux = Path(DATA) / "faux.db"; faux.write_bytes(b"ceci n'est pas une base sqlite " * 50)
try:
    sauvegardes.creer(faux, DATA, "manuel", datetime(2030, 1, 1, 1, 1, 1)); leve = False
except Exception:
    leve = True
v("une base corrompue lève une erreur", leve)
v("... et ne laisse ni sauvegarde ni fichier partiel", not any("20300101" in p.name for p in DOSSIER.iterdir()) and not any(p.name.startswith(".copie-") or p.name.endswith(".partiel") for p in DOSSIER.iterdir()))

# --- conservation : 14 automatiques, 10 manuelles
base = datetime(2026, 6, 1, 3, 0, 0)
for i in range(18):
    sauvegardes.creer(DB, DATA, "auto", base + timedelta(days=i))
for i in range(13):
    sauvegardes.creer(DB, DATA, "manuel", base + timedelta(days=i, hours=1))
liste = sauvegardes.lister(DATA)
autos = [e for e in liste if e["genre"] == "auto"]; manuels = [e for e in liste if e["genre"] == "manuel"]
v("on garde 14 sauvegardes automatiques", len(autos) == 14)
v("ce sont les plus récentes (les 4 plus anciennes sont supprimées)", autos[0]["date"].startswith("2026-06-18") and autos[-1]["date"].startswith("2026-06-05"))
v("on garde 10 sauvegardes manuelles", len(manuels) == 10)
v("la liste est triée de la plus récente à la plus ancienne", [e["date"] for e in liste] == sorted([e["date"] for e in liste], reverse=True))

# --- sauvegarde automatique quotidienne
for p in list(DOSSIER.glob("app-*.db.gz")): p.unlink()
t0 = datetime(2026, 7, 1, 3, 0, 0)
v("pas de sauvegarde : une automatique est créée", sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA, t0) is not None)
v("moins de 24 h après : rien de nouveau", sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA, t0 + timedelta(hours=23)) is None)
v("une sauvegarde manuelle récente ne remplace pas l'automatique", (sauvegardes.creer(DB, DATA, "manuel", t0 + timedelta(hours=23, minutes=59)) and sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA, t0 + timedelta(hours=24, minutes=1)) is not None))
v("24 h après : une nouvelle automatique", len([e for e in sauvegardes.lister(DATA) if e["genre"] == "auto"]) == 2)
# verrou : un autre processus est déjà en train de sauvegarder
fd = open(DOSSIER / ".verrou", "w"); fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
v("verrou pris par un autre worker : on ne sauvegarde pas en double", sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA, t0 + timedelta(days=5)) is None)
fcntl.flock(fd, fcntl.LOCK_UN); fd.close()
v("verrou libéré : la sauvegarde repart", sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA, t0 + timedelta(days=5)) is not None)

# --- alerte
v("sauvegarde fraîche : pas d'alerte", sauvegardes.etat(DATA, t0 + timedelta(days=5, hours=2))["alerte"] is None)
v("plus de 36 h sans sauvegarde automatique : alerte", "36 heures" in (sauvegardes.etat(DATA, t0 + timedelta(days=5, hours=40))["alerte"] or ""))
for p in list(DOSSIER.glob("app-*.db.gz")): p.unlink()
v("aucune sauvegarde : alerte", sauvegardes.etat(DATA)["alerte"] is not None and sauvegardes.etat(DATA)["derniere_automatique"] is None)

# --- noms invalides (traversée de dossier)
for mauvais in ("../app.db", "app.db", "app-20260101-000000-auto.db.gz/../../x", "/etc/passwd", "app-1-2-auto.db.gz", None, "app-20260101-000000-autre.db.gz"):
    v(f"nom refusé : {mauvais!r}", not sauvegardes.nom_valide(mauvais))

# --- restauration
point = sauvegardes.creer(DB, DATA, "manuel")
avant = nb(DB, "dossiers"); avant_mandats = nb(DB, "mandats")
conn = sqlite3.connect(DB); conn.execute("delete from dossiers"); conn.execute("delete from mandats"); conn.commit(); conn.close()
v("(préparation) la base a été vidée de ses dossiers", nb(DB, "dossiers") == 0 and avant > 0)
garde = sauvegardes.restaurer(DB, DATA, point["nom"])
v("restauration : les dossiers et mandats sont revenus", nb(DB, "dossiers") == avant and nb(DB, "mandats") == avant_mandats)
v("restauration : l'état d'avant a été gardé", garde["genre"] == "avant-restauration" and (DOSSIER / garde["nom"]).exists())
v("la base restaurée est intègre", sqlite3.connect(DB).execute("pragma integrity_check").fetchone()[0] == "ok")
for mauvais in ("../app.db", "app-20200101-000000-auto.db.gz"):
    try:
        sauvegardes.restaurer(DB, DATA, mauvais); leve = False
    except (ValueError, FileNotFoundError):
        leve = True
    v(f"restaurer refuse {mauvais!r}", leve)
# sauvegarde corrompue : la base n'est pas touchée
corrompue = DOSSIER / "app-20200101-000000-manuel.db.gz"
corrompue.write_bytes(gzip.compress(b"pas une base" * 100))
avant = nb(DB, "dossiers")
try:
    sauvegardes.restaurer(DB, DATA, corrompue.name); leve = False
except Exception:
    leve = True
v("une sauvegarde corrompue ne remplace pas la base", leve and nb(DB, "dossiers") == avant)
corrompue.unlink()

# --- ligne de commande
env = {**os.environ, "DATA_DIR": DATA}
r = subprocess.run([sys.executable, os.path.join(RACINE, "sauvegardes.py"), "lister"], capture_output=True, text=True, env=env)
v("CLI lister : affiche les sauvegardes", r.returncode == 0 and point["nom"] in r.stdout, r.stderr[-300:])
conn = sqlite3.connect(DB); conn.execute("delete from dossiers"); conn.commit(); conn.close()
r = subprocess.run([sys.executable, os.path.join(RACINE, "sauvegardes.py"), "restaurer", point["nom"]], capture_output=True, text=True, env=env)
v("CLI restaurer : remet les dossiers", r.returncode == 0 and nb(DB, "dossiers") == avant, r.stderr[-300:] + r.stdout[-300:])
r = subprocess.run([sys.executable, os.path.join(RACINE, "sauvegardes.py")], capture_output=True, text=True, env=env)
v("CLI sans argument : aide, code 1", r.returncode == 1 and "Restauration" in r.stdout)

# --- routes
v("anonyme : 401 (liste, création, téléchargement)", anon.get("/api/sauvegardes").status_code == 401 and anon.post("/api/sauvegardes").status_code == 401 and anon.get(f"/api/sauvegardes/{point['nom']}").status_code == 401)
for nom, c in (("admin secondaire", sec), ("commercial", com), ("animateur", anim)):
    v(f"{nom} : 403 partout", c.get("/api/sauvegardes").status_code == 403 and c.post("/api/sauvegardes").status_code == 403 and c.get(f"/api/sauvegardes/{point['nom']}").status_code == 403)
r = adm.get("/api/sauvegardes"); j = r.get_json()
v("admin : la liste contient la sauvegarde", r.status_code == 200 and any(e["nom"] == point["nom"] for e in j["sauvegardes"]))
v("admin : alerte (aucune automatique récente)", j["alerte"] is not None)
r = adm.post("/api/sauvegardes"); j = r.get_json()
v("admin : sauvegarde manuelle créée (201)", r.status_code == 201 and (DOSSIER / j["nom"]).exists() and j["genre"] == "manuel")
r2 = adm.post("/api/sauvegardes")
v("deux créations dans la même seconde : deux fichiers distincts", r2.status_code == 201 and r2.get_json()["nom"] != j["nom"])
r = adm.get(f"/api/sauvegardes/{j['nom']}")
v("téléchargement : fichier gzip d'une base valide", r.status_code == 200 and "attachment" in r.headers.get("Content-Disposition", "") and r.headers.get("Cache-Control") == "no-store" and r.data[:2] == b"\x1f\x8b")
t = tempfile.NamedTemporaryFile(suffix=".db", delete=False); t.write(gzip.decompress(r.data)); t.close()
v("... et le contenu téléchargé est une base intègre", sqlite3.connect(t.name).execute("pragma integrity_check").fetchone()[0] == "ok" and nb(t.name, "dossiers") == nb(DB, "dossiers"))
v("téléchargement d'un nom inconnu : 404", adm.get("/api/sauvegardes/app-20200101-000000-auto.db.gz").status_code == 404)
v("téléchargement avec traversée de dossier : 404", adm.get("/api/sauvegardes/..%2Fapp.db").status_code == 404 and adm.get("/api/sauvegardes/app.db").status_code == 404)
with app.app_context():
    rows = [r["libelle"] for r in server.get_db().execute("select libelle from journal_activite where categorie='securite'")]
v("la création et le téléchargement sont dans le journal", any("créé une sauvegarde" in x for x in rows) and any("téléchargé une sauvegarde" in x for x in rows))
v("après une sauvegarde automatique récente, plus d'alerte", (sauvegardes.sauvegarde_automatique_si_necessaire(DB, DATA) is not None) and adm.get("/api/sauvegardes").get_json()["alerte"] is None)

print(f"{n} vérifications", "OK" if not echecs else f"-- {len(echecs)} ÉCHEC(S)")
print("-- FINAL TOUT OK" if not echecs else "-- FINAL DES ECHECS")
sys.exit(1 if echecs else 0)
