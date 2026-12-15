"""Sauvegardes de la base de données SQLite.

Chaque sauvegarde est une copie cohérente de la base (API de sauvegarde de SQLite, sans arrêter
l'appli), vérifiée par `PRAGMA integrity_check`, puis compressée dans DATA_DIR/sauvegardes.

Restauration (en production : `railway ssh`, puis dans le dossier de l'appli) :
    python3 sauvegardes.py lister
    python3 sauvegardes.py restaurer app-20261215-030000-auto.db.gz
La base actuelle est d'abord sauvegardée (« avant-restauration »), puis remplacée par la copie.
"""
import fcntl
import gzip
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    FUSEAU_PARIS = ZoneInfo("Europe/Paris")
except Exception:  # tzdata absent : on retombe sur l'heure du serveur
    FUSEAU_PARIS = None

GENRES = ("auto", "manuel", "avant-restauration")
# Combien de sauvegardes on garde par genre (les plus récentes).
CONSERVATION = {"auto": 14, "manuel": 10, "avant-restauration": 5}
# Une sauvegarde automatique est refaite dès que la dernière a plus de cet âge.
AGE_MAX_AUTO = timedelta(hours=24)
# Au-delà, l'interface alerte : la sauvegarde automatique ne fonctionne plus.
AGE_ALERTE = timedelta(hours=36)

_NOM = re.compile(r"^app-(\d{8})-(\d{6})-(auto|manuel|avant-restauration)\.db\.gz$")


def maintenant():
    return datetime.now(FUSEAU_PARIS).replace(tzinfo=None) if FUSEAU_PARIS else datetime.now()


def dossier_sauvegardes(data_dir):
    dossier = Path(data_dir) / "sauvegardes"
    dossier.mkdir(parents=True, exist_ok=True)
    return dossier


def nom_valide(nom):
    return isinstance(nom, str) and _NOM.match(nom) is not None


def _date_du_nom(nom):
    m = _NOM.match(nom)
    return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")


def lister(data_dir):
    """Sauvegardes présentes, la plus récente en premier."""
    dossier = dossier_sauvegardes(data_dir)
    elements = []
    for chemin in dossier.iterdir():
        m = _NOM.match(chemin.name)
        if not m:
            continue
        elements.append({
            "nom": chemin.name,
            "genre": m.group(3),
            "date": _date_du_nom(chemin.name).isoformat(timespec="seconds"),
            "taille": chemin.stat().st_size,
        })
    elements.sort(key=lambda e: (e["date"], e["nom"]), reverse=True)
    return elements


def derniere_automatique(data_dir):
    return next((e for e in lister(data_dir) if e["genre"] == "auto"), None)


def etat(data_dir, maintenant_=None):
    """Résumé pour l'interface : liste, dernière sauvegarde automatique et alerte éventuelle."""
    maintenant_ = maintenant_ or maintenant()
    liste = lister(data_dir)
    derniere = next((e for e in liste if e["genre"] == "auto"), None)
    alerte = None
    if derniere is None:
        alerte = "Aucune sauvegarde automatique n'a encore été faite."
    elif maintenant_ - datetime.fromisoformat(derniere["date"]) > AGE_ALERTE:
        alerte = "La dernière sauvegarde automatique date de plus de 36 heures."
    return {"sauvegardes": liste, "derniere_automatique": derniere, "alerte": alerte}


def _verifier(chemin_db):
    """Ouvre la copie et exige que SQLite la déclare intègre."""
    base = sqlite3.connect(chemin_db)
    try:
        resultat = base.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        base.close()
    if resultat != "ok":
        raise RuntimeError(f"La copie de la base est corrompue : {resultat}")


def _appliquer_conservation(data_dir):
    par_genre = {}
    for e in lister(data_dir):
        par_genre.setdefault(e["genre"], []).append(e)
    dossier = dossier_sauvegardes(data_dir)
    for genre, elements in par_genre.items():
        for ancien in elements[CONSERVATION[genre]:]:
            try:
                (dossier / ancien["nom"]).unlink()
            except FileNotFoundError:
                pass


def creer(db_path, data_dir, genre="manuel", maintenant_=None):
    """Crée une sauvegarde vérifiée et compressée. Retourne son descriptif ; lève une exception
    (et ne laisse aucun fichier partiel) si la copie n'est pas intègre."""
    if genre not in GENRES:
        raise ValueError("genre inconnu")
    dossier = dossier_sauvegardes(data_dir)
    moment = maintenant_ or maintenant()
    nom = f"app-{moment.strftime('%Y%m%d-%H%M%S')}-{genre}.db.gz"
    while (dossier / nom).exists():  # deux sauvegardes dans la même seconde : on décale d'une seconde
        moment += timedelta(seconds=1)
        nom = f"app-{moment.strftime('%Y%m%d-%H%M%S')}-{genre}.db.gz"
    final = dossier / nom
    brut = tempfile.NamedTemporaryFile(dir=dossier, prefix=".copie-", suffix=".db", delete=False)
    brut.close()
    partiel = dossier / (nom + ".partiel")
    try:
        source = sqlite3.connect(db_path, timeout=30)
        destination = sqlite3.connect(brut.name)
        try:
            source.backup(destination)
            # La copie hérite du mode WAL de la base : on la ramène à un fichier unique, sans fichiers annexes.
            destination.execute("PRAGMA journal_mode = DELETE")
        finally:
            destination.close()
            source.close()
        _verifier(brut.name)
        with open(brut.name, "rb") as lu, gzip.open(partiel, "wb", compresslevel=6) as ecrit:
            shutil.copyfileobj(lu, ecrit)
        os.replace(partiel, final)
    finally:
        for temporaire in (Path(brut.name), Path(brut.name + "-wal"), Path(brut.name + "-shm"), Path(brut.name + "-journal"), partiel):
            try:
                temporaire.unlink()
            except FileNotFoundError:
                pass
    _appliquer_conservation(data_dir)
    return {"nom": nom, "genre": genre, "date": _date_du_nom(nom).isoformat(timespec="seconds"), "taille": final.stat().st_size}


def sauvegarde_automatique_si_necessaire(db_path, data_dir, maintenant_=None):
    """À appeler régulièrement par chaque worker : le verrou fait qu'un seul fait le travail à la
    fois, et la dernière sauvegarde automatique est revérifiée sous verrou. Retourne le descriptif
    de la sauvegarde créée, ou None."""
    maintenant_ = maintenant_ or maintenant()
    dossier = dossier_sauvegardes(data_dir)
    with open(dossier / ".verrou", "w") as verrou:
        try:
            fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None  # un autre worker est en train de sauvegarder
        derniere = derniere_automatique(data_dir)
        if derniere and maintenant_ - datetime.fromisoformat(derniere["date"]) < AGE_MAX_AUTO:
            return None
        return creer(db_path, data_dir, "auto", maintenant_)


def restaurer(db_path, data_dir, nom):
    """Remplace le contenu de la base par celui d'une sauvegarde (après avoir sauvegardé l'état actuel)."""
    if not nom_valide(nom):
        raise ValueError("nom de sauvegarde invalide")
    chemin = dossier_sauvegardes(data_dir) / nom
    if not chemin.exists():
        raise FileNotFoundError(nom)
    with tempfile.TemporaryDirectory(dir=dossier_sauvegardes(data_dir)) as tmp:
        copie = Path(tmp) / "restauration.db"
        with gzip.open(chemin, "rb") as lu, open(copie, "wb") as ecrit:
            shutil.copyfileobj(lu, ecrit)
        _verifier(copie)
        garde = creer(db_path, data_dir, "avant-restauration")
        source = sqlite3.connect(copie)
        destination = sqlite3.connect(db_path, timeout=60)
        try:
            source.backup(destination)
        finally:
            source.close()
            destination.close()
    return garde


def _cli(argv):
    from pathlib import Path as _P

    base = _P(__file__).resolve().parent
    data_dir = _P(os.environ.get("DATA_DIR", base))
    db_path = data_dir / "app.db"
    if len(argv) >= 2 and argv[1] == "lister":
        for e in lister(data_dir):
            print(f"{e['nom']}  {e['taille'] / 1024:.0f} Ko")
        return 0
    if len(argv) >= 3 and argv[1] == "restaurer":
        garde = restaurer(db_path, data_dir, argv[2])
        print(f"Base restaurée depuis {argv[2]}. L'état précédent est gardé dans {garde['nom']}.")
        print("Redémarrez l'application pour que tous les processus repartent de cette base.")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
