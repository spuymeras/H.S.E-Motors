import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlparse

from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory, session
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import assistant_google
import etat_des_lieux
import google_avis
import journal
import sauvegardes

try:
    import email_config
except ModuleNotFoundError:
    # Absent en production par design (voir .gitignore) : les réglages viennent
    # alors uniquement des variables d'environnement, via parametre_email().
    email_config = None

BASE_DIR = Path(__file__).resolve().parent

# En production, DATA_DIR pointe vers un volume persistant (ex: /data sur Railway) pour que
# la base de données survive aux redéploiements. En local, elle reste à côté du code.
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "app.db"
SECRET_KEY_PATH = BASE_DIR / "secret.key"

app = Flask(__name__, static_folder="static", static_url_path="")
# Railway (et la plupart des hébergeurs) placent l'app derrière un proxy : sans ça,
# request.remote_addr renverrait l'IP interne du proxy pour tout le monde, rendant
# la limitation par IP inutile.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

# En production, définissez la variable d'environnement SECRET_KEY (l'hébergeur la fournit
# dans son tableau de bord). En local, une clé est générée une fois et stockée dans secret.key.
if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
else:
    if not SECRET_KEY_PATH.exists():
        SECRET_KEY_PATH.write_text(secrets.token_hex(32))
    app.secret_key = SECRET_KEY_PATH.read_text().strip()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
# Photos d'états des lieux : déjà réduites par le téléphone, 8 Mo est une limite large.
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024


def parametre_email(nom):
    """Variable d'environnement en priorité (production), sinon email_config.py (local)."""
    valeur_locale = getattr(email_config, nom, "") if email_config else ""
    return os.environ.get(nom) or valeur_locale


# ---------- Base de données ----------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute("PRAGMA journal_mode = WAL")
        g.db.execute("PRAGMA busy_timeout = 5000")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.before_request
def journal_avant_requete():
    """Photographie la ligne concernée avant une modification, pour le journal d'activité."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.endpoint in journal.ROUTES:
        try:
            journal.avant_requete(get_db())
        except Exception:
            app.logger.exception("Journal d'activité : lecture avant requête impossible")


@app.after_request
def journal_apres_requete(reponse):
    """Enregistre dans le journal les actions réussies. Une erreur ici ne doit jamais casser la requête."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and (
        request.endpoint in journal.ROUTES or request.endpoint in journal.ROUTES_SIMPLES
    ):
        try:
            journal.apres_requete(get_db(), reponse)
        except Exception:
            app.logger.exception("Journal d'activité : enregistrement impossible")
    return reponse


SCHEMA = """
CREATE TABLE IF NOT EXISTS entreprises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nom TEXT NOT NULL,
    couleur TEXT NOT NULL,
    objectif_ca_ht_brut REAL
);

CREATE TABLE IF NOT EXISTS commerciaux (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nom TEXT NOT NULL,
    entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
    taux REAL,
    actif INTEGER NOT NULL DEFAULT 1,
    objectif_ca_ht_brut REAL
);

CREATE TABLE IF NOT EXISTS utilisateurs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identifiant TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'admin_secondaire', 'commercial', 'animateur')),
    commercial_id INTEGER REFERENCES commerciaux(id),
    nom TEXT,
    kpi_order TEXT,
    kpi_reduits TEXT
);

CREATE TABLE IF NOT EXISTS dossiers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
    date TEXT NOT NULL,
    client TEXT NOT NULL,
    voiture TEXT NOT NULL,
    plaque TEXT,
    garantie_achat REAL NOT NULL DEFAULT 0,
    garantie_prix_vendu REAL NOT NULL DEFAULT 0,
    mandat_total REAL NOT NULL DEFAULT 0,
    frais_intermediation REAL NOT NULL DEFAULT 0,
    nettoyage REAL NOT NULL DEFAULT 0,
    commission_agence REAL NOT NULL DEFAULT 0,
    achat_livraison REAL NOT NULL DEFAULT 0,
    vente_livraison REAL NOT NULL DEFAULT 0,
    exporte_excel_le TEXT,
    role_commercial TEXT NOT NULL DEFAULT 'les_deux',
    moyen_paiement TEXT NOT NULL DEFAULT '',
    livre INTEGER NOT NULL DEFAULT 0
);

-- Suivi des ventes (admins) : une ligne de suivi par dossier. Voiture, plaque, client, frais, moyen de
-- paiement viennent du dossier ; seuls les champs ci-dessous sont saisis à la main par l'admin.
CREATE TABLE IF NOT EXISTS suivi_ventes (
    dossier_id INTEGER PRIMARY KEY,
    date_encaissement TEXT NOT NULL DEFAULT '',
    montant_cashsentinel REAL,
    frais_cashsentinel REAL,
    date_cashsentinel TEXT NOT NULL DEFAULT '',
    drive_acheteur TEXT NOT NULL DEFAULT '',
    manquant_acheteur TEXT NOT NULL DEFAULT '',
    drive_vendeur TEXT NOT NULL DEFAULT '',
    manquant_vendeur TEXT NOT NULL DEFAULT '',
    facture_inter TEXT NOT NULL DEFAULT '',
    facture_presta TEXT NOT NULL DEFAULT '',
    facture_com TEXT NOT NULL DEFAULT '',
    cashsentinel TEXT NOT NULL DEFAULT ''  -- colonne abandonnée (la colonne « CashSentinel » du tableau a été supprimée), inutilisée
);

CREATE TABLE IF NOT EXISTS retrocommissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dossier_id INTEGER NOT NULL UNIQUE REFERENCES dossiers(id),
    commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
    role TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reinitialisations_mdp (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    utilisateur_id INTEGER NOT NULL REFERENCES utilisateurs(id),
    code_hash TEXT NOT NULL,
    expire_le TEXT NOT NULL,
    utilise INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tentatives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    identifiant TEXT,
    ip TEXT NOT NULL,
    reussi INTEGER NOT NULL,
    horodatage TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS avis_google (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dossier_id INTEGER NOT NULL REFERENCES dossiers(id),
    commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
    nom_client TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('vendeur', 'acheteur')),
    cree_le TEXT NOT NULL,
    UNIQUE(dossier_id, role)
);

-- Ancien compteur mensuel d'avis Google (avant les fiches individuelles), conservé en
-- lecture seule pour les mois déjà écoulés au moment de la migration (voir migrer_db
-- et avis_obtenus_mensuel). Créée vide dès le premier démarrage sur les installations
-- neuves, pour que le code n'ait jamais à distinguer "table absente" de "table vide".
CREATE TABLE IF NOT EXISTS google_connexions (
    entreprise_id INTEGER PRIMARY KEY REFERENCES entreprises(id),
    email TEXT,
    refresh_token TEXT NOT NULL,
    lieu_id TEXT,
    lieu_nom TEXT,
    lieux_json TEXT,
    connecte_le TEXT NOT NULL,
    derniere_sync TEXT,
    derniere_tentative TEXT,
    derniere_erreur TEXT
);

CREATE TABLE IF NOT EXISTS avis_google_recus (
    review_id TEXT PRIMARY KEY,
    entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
    auteur TEXT NOT NULL,
    note INTEGER NOT NULL,
    commentaire TEXT NOT NULL DEFAULT '',
    cree_le TEXT,
    maj_le TEXT,
    recupere_le TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS avis_google_legacy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
    mois TEXT NOT NULL,
    avis_obtenus INTEGER NOT NULL DEFAULT 0,
    UNIQUE(commercial_id, mois)
);

CREATE TABLE IF NOT EXISTS refacturations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
    mois TEXT NOT NULL,
    nombre_call_center INTEGER NOT NULL DEFAULT 0,
    nombre_leads_meta INTEGER NOT NULL DEFAULT 0,
    montant_leboncoin REAL NOT NULL DEFAULT 0,
    UNIQUE(commercial_id, mois)
);

CREATE TABLE IF NOT EXISTS tarifs_refacturation (
    categorie TEXT PRIMARY KEY,
    prix_unitaire REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS charges_fixes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
    mois TEXT NOT NULL,
    nom TEXT NOT NULL,
    montant REAL NOT NULL DEFAULT 0,
    recurrente INTEGER NOT NULL DEFAULT 1,
    sans_tva INTEGER NOT NULL DEFAULT 0
);

-- Mois pour lesquels les charges récurrentes ont déjà été reportées : un mois n'est généré qu'une fois, pour
-- qu'une charge supprimée ne réapparaisse jamais.
CREATE TABLE IF NOT EXISTS charges_fixes_reports (
    mois TEXT PRIMARY KEY,
    genere_le TEXT NOT NULL
);

-- Suivi des mandats en cours (véhicules en stock) : remplace le tableur de suivi.
-- commentaire_orkhan est le « commentaire du commercial » (nom de colonne conservé).
CREATE TABLE IF NOT EXISTS mandats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
    commercial_id INTEGER REFERENCES commerciaux(id),
    marque TEXT NOT NULL,
    modele TEXT NOT NULL DEFAULT '',
    prix_net_vendeur REAL NOT NULL DEFAULT 0,
    prix_affiche REAL NOT NULL DEFAULT 0,
    date_dernier_appel TEXT NOT NULL DEFAULT '',
    lien_etude TEXT NOT NULL DEFAULT '',
    commentaire_sharif TEXT NOT NULL DEFAULT '',
    commentaire_orkhan TEXT NOT NULL DEFAULT '',
    date_entree_stock TEXT NOT NULL,
    maj_le TEXT NOT NULL,
    maj_par TEXT NOT NULL DEFAULT ''
);

-- Appareils (téléphones, ordinateurs) inscrits aux rappels push, et journal des envois quotidiens.
CREATE TABLE IF NOT EXISTS push_abonnements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    utilisateur_id INTEGER NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    cree_le TEXT NOT NULL,
    dernier_succes TEXT
);

-- Notifications à lire dans l'appli : commentaires déposés sur un mandat (une seule non lue par mandat), et
-- état des documents d'un dossier (type 'documents_incomplets' ou 'dossier_valide', une seule non lue par dossier et par type).
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commercial_id INTEGER NOT NULL,
    mandat_id INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'commentaire',
    dossier_id INTEGER,
    auteur_id INTEGER,
    auteur TEXT NOT NULL,
    vehicule TEXT NOT NULL DEFAULT '',
    texte TEXT NOT NULL DEFAULT '',
    cree_le TEXT NOT NULL,
    lu_le TEXT
);

-- Retours d'un commercial sur un « Dossier incomplet » (traité, ou commentaire) : une notification pour le
-- compte admin qui a signalé le manque. destinataire_id = utilisateurs.id.
CREATE TABLE IF NOT EXISTS retours_suivi (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    destinataire_id INTEGER NOT NULL,
    dossier_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    auteur TEXT NOT NULL,
    vehicule TEXT NOT NULL DEFAULT '',
    texte TEXT NOT NULL DEFAULT '',
    cree_le TEXT NOT NULL,
    lu_le TEXT
);
CREATE INDEX IF NOT EXISTS idx_retours_destinataire ON retours_suivi(destinataire_id, lu_le);

-- Assistant du matin : compte Google connecté (lecture seule de l'agenda et de Gmail), jeton chiffré, et récap
-- généré chaque jour (expéditeurs, objets, rendez-vous ; jamais le corps des mails), effacé après 7 jours.
CREATE TABLE IF NOT EXISTS assistant_connexions (
    utilisateur_id INTEGER PRIMARY KEY,
    email TEXT,
    refresh_token TEXT NOT NULL,
    connecte_le TEXT NOT NULL,
    derniere_erreur TEXT,
    actif INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS recaps_assistant (
    utilisateur_id INTEGER NOT NULL,
    jour TEXT NOT NULL,
    contenu TEXT,
    genere_le TEXT,
    erreur TEXT,
    tentatives INTEGER NOT NULL DEFAULT 0,
    derniere_tentative TEXT,
    PRIMARY KEY (utilisateur_id, jour)
);

-- Journal d'activité (admin principal) : qui a fait quoi, et quand. utilisateur_nom est une copie, pour
-- rester lisible même si le compte est supprimé ensuite. Jamais de mot de passe ni de message privé ici.
CREATE TABLE IF NOT EXISTS journal_activite (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cree_le TEXT NOT NULL,
    utilisateur_id INTEGER,
    utilisateur_nom TEXT,
    role TEXT,
    categorie TEXT NOT NULL,
    libelle TEXT NOT NULL,
    detail TEXT,
    cible_type TEXT,
    cible_id INTEGER,
    ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_cree_le ON journal_activite(cree_le);

-- Historique des commentaires d'un commercial sur un dossier, affiché dans la colonne « Commentaire » du Suivi ventes.
CREATE TABLE IF NOT EXISTS suivi_commentaires (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dossier_id INTEGER NOT NULL,
    auteur TEXT NOT NULL,
    texte TEXT NOT NULL,
    cree_le TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suivi_commentaires_dossier ON suivi_commentaires(dossier_id);

-- Messagerie interne : un message d'un compte à un autre, privé entre les deux. lu_le : vide tant que le
-- destinataire n'a pas ouvert la conversation.
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    expediteur_id INTEGER NOT NULL,
    destinataire_id INTEGER NOT NULL,
    texte TEXT NOT NULL,
    cree_le TEXT NOT NULL,
    lu_le TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_destinataire ON messages (destinataire_id, lu_le);
CREATE INDEX IF NOT EXISTS idx_messages_paire ON messages (expediteur_id, destinataire_id, id);

CREATE TABLE IF NOT EXISTS push_envois (
    cle TEXT PRIMARY KEY,
    envoye_le TEXT NOT NULL
);

-- Recherches clients : ce que cherche un client (véhicule, budget) et comment le joindre.
CREATE TABLE IF NOT EXISTS recherches_clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
    commercial_id INTEGER REFERENCES commerciaux(id),
    nom TEXT NOT NULL,
    prenom TEXT NOT NULL,
    telephone TEXT NOT NULL,
    marque TEXT NOT NULL DEFAULT '',
    modele TEXT NOT NULL DEFAULT '',
    carburant TEXT NOT NULL DEFAULT '',
    boite TEXT NOT NULL DEFAULT '',
    annee INTEGER,
    motorisation TEXT NOT NULL DEFAULT '',
    prix REAL,
    couleur TEXT NOT NULL DEFAULT '',
    cree_le TEXT NOT NULL,
    maj_le TEXT NOT NULL,
    maj_par TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS etats_des_lieux (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entreprise_id INTEGER NOT NULL,
    utilisateur_id INTEGER NOT NULL,
    agent_nom TEXT NOT NULL,
    statut TEXT NOT NULL DEFAULT 'brouillon',
    donnees TEXT NOT NULL DEFAULT '{}',
    cree_le TEXT NOT NULL,
    modifie_le TEXT NOT NULL,
    termine_le TEXT,
    pdf_expire_le TEXT
);
"""


def migrer_db(db):
    colonnes = {row["name"] for row in db.execute("PRAGMA table_info(dossiers)")}
    if "frais_intermediation" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN frais_intermediation REAL NOT NULL DEFAULT 0")
    if "exporte_excel_le" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN exporte_excel_le TEXT")
    if "nettoyage" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN nettoyage REAL NOT NULL DEFAULT 0")
    if "commission_agence" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN commission_agence REAL NOT NULL DEFAULT 0")
    if "achat_livraison" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN achat_livraison REAL NOT NULL DEFAULT 0")
    if "vente_livraison" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN vente_livraison REAL NOT NULL DEFAULT 0")
    if "role_commercial" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN role_commercial TEXT NOT NULL DEFAULT 'les_deux'")
    if "moyen_paiement" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN moyen_paiement TEXT NOT NULL DEFAULT ''")
    if "livre" not in colonnes:
        db.execute("ALTER TABLE dossiers ADD COLUMN livre INTEGER NOT NULL DEFAULT 0")

    # Table des mandats déjà présente dans un état antérieur : on ajoute les colonnes manquantes
    # (ALTER TABLE exige une valeur par défaut pour les colonnes NOT NULL).
    colonnes_mandats = {row["name"] for row in db.execute("PRAGMA table_info(mandats)")}
    for nom_colonne, definition in (
        ("commercial_id", "INTEGER REFERENCES commerciaux(id)"),
        ("modele", "TEXT NOT NULL DEFAULT ''"),
        ("prix_net_vendeur", "REAL NOT NULL DEFAULT 0"),
        ("prix_affiche", "REAL NOT NULL DEFAULT 0"),
        ("date_dernier_appel", "TEXT NOT NULL DEFAULT ''"),
        ("lien_etude", "TEXT NOT NULL DEFAULT ''"),
        ("commentaire_sharif", "TEXT NOT NULL DEFAULT ''"),
        ("commentaire_orkhan", "TEXT NOT NULL DEFAULT ''"),
        ("date_entree_stock", "TEXT NOT NULL DEFAULT ''"),
        ("maj_le", "TEXT NOT NULL DEFAULT ''"),
        ("maj_par", "TEXT NOT NULL DEFAULT ''"),
    ):
        if colonnes_mandats and nom_colonne not in colonnes_mandats:
            db.execute(f"ALTER TABLE mandats ADD COLUMN {nom_colonne} {definition}")

    colonnes_commerciaux = {row["name"] for row in db.execute("PRAGMA table_info(commerciaux)")}
    if "objectif_ca_ht_brut" not in colonnes_commerciaux:
        db.execute("ALTER TABLE commerciaux ADD COLUMN objectif_ca_ht_brut REAL")
    if "supprime" not in colonnes_commerciaux:
        db.execute("ALTER TABLE commerciaux ADD COLUMN supprime INTEGER NOT NULL DEFAULT 0")

    colonnes_entreprises = {row["name"] for row in db.execute("PRAGMA table_info(entreprises)")}
    if "objectif_ca_ht_brut" not in colonnes_entreprises:
        db.execute("ALTER TABLE entreprises ADD COLUMN objectif_ca_ht_brut REAL")
    # Note et nombre d'avis Google saisis à la main (en attendant l'extraction automatique).
    if "note_google" not in colonnes_entreprises:
        db.execute("ALTER TABLE entreprises ADD COLUMN note_google REAL")
    if "nb_avis_google" not in colonnes_entreprises:
        db.execute("ALTER TABLE entreprises ADD COLUMN nb_avis_google INTEGER")
    # Adresse de l'agence, imprimée en en-tête des états des lieux.
    if "adresse" not in colonnes_entreprises:
        db.execute("ALTER TABLE entreprises ADD COLUMN adresse TEXT")

    colonnes_utilisateurs = {row["name"] for row in db.execute("PRAGMA table_info(utilisateurs)")}
    if "nom" not in colonnes_utilisateurs:
        db.execute("ALTER TABLE utilisateurs ADD COLUMN nom TEXT")
    if "kpi_order" not in colonnes_utilisateurs:
        db.execute("ALTER TABLE utilisateurs ADD COLUMN kpi_order TEXT")
    if "kpi_reduits" not in colonnes_utilisateurs:
        db.execute("ALTER TABLE utilisateurs ADD COLUMN kpi_reduits TEXT")

    schema_utilisateurs = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'utilisateurs'"
    ).fetchone()[0]
    if "'animateur'" not in schema_utilisateurs:
        db.executescript(
            """
            CREATE TABLE utilisateurs_nouveau (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                identifiant TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'commercial', 'animateur')),
                commercial_id INTEGER REFERENCES commerciaux(id),
                nom TEXT,
                kpi_order TEXT,
                kpi_reduits TEXT
            );
            INSERT INTO utilisateurs_nouveau (id, identifiant, password_hash, role, commercial_id, nom, kpi_order, kpi_reduits)
                SELECT id, identifiant, password_hash, role, commercial_id, nom, kpi_order, kpi_reduits FROM utilisateurs;
            DROP TABLE utilisateurs;
            ALTER TABLE utilisateurs_nouveau RENAME TO utilisateurs;
            """
        )

    schema_utilisateurs = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'utilisateurs'"
    ).fetchone()[0]
    if "'admin_secondaire'" not in schema_utilisateurs:
        db.executescript(
            """
            CREATE TABLE utilisateurs_nouveau (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                identifiant TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'admin_secondaire', 'commercial', 'animateur')),
                commercial_id INTEGER REFERENCES commerciaux(id),
                nom TEXT,
                kpi_order TEXT,
                kpi_reduits TEXT
            );
            INSERT INTO utilisateurs_nouveau (id, identifiant, password_hash, role, commercial_id, nom, kpi_order, kpi_reduits)
                SELECT id, identifiant, password_hash, role, commercial_id, nom, kpi_order, kpi_reduits FROM utilisateurs;
            DROP TABLE utilisateurs;
            ALTER TABLE utilisateurs_nouveau RENAME TO utilisateurs;
            """
        )

    # Suivi ventes : les colonnes documents acheteur / vendeur passent de Oui / Non à Complet / Incomplet.
    # Les valeurs déjà saisies sont converties (sans effet une fois la conversion faite).
    for colonne in ("drive_acheteur", "drive_vendeur"):
        db.execute(f"UPDATE suivi_ventes SET {colonne} = CASE {colonne} WHEN 'Oui' THEN 'Complet' ELSE 'Incomplet' END WHERE {colonne} IN ('Oui', 'Non')")

    colonnes_notifications = {row["name"] for row in db.execute("PRAGMA table_info(notifications)")}
    if "dossier_id" not in colonnes_notifications:
        db.execute("ALTER TABLE notifications ADD COLUMN dossier_id INTEGER")
    if "auteur_id" not in colonnes_notifications:
        db.execute("ALTER TABLE notifications ADD COLUMN auteur_id INTEGER")

    # Accès au suivi mandat, réglable compte par compte (1 = oui, par défaut pour tout le monde).
    colonnes_utilisateurs = {row["name"] for row in db.execute("PRAGMA table_info(utilisateurs)")}
    if "acces_mandats" not in colonnes_utilisateurs:
        db.execute("ALTER TABLE utilisateurs ADD COLUMN acces_mandats INTEGER NOT NULL DEFAULT 1")

    # Charges fixes : passage d'une liste globale unique à une liste par entreprise et
    # par mois. Les anciennes lignes (sans notion d'entreprise/mois) sont rattachées à
    # la première entreprise existante et au mois courant plutôt que d'être perdues.
    colonnes_charges = {row["name"] for row in db.execute("PRAGMA table_info(charges_fixes)")}
    if colonnes_charges and "entreprise_id" not in colonnes_charges:
        anciennes_charges = db.execute("SELECT nom, montant FROM charges_fixes").fetchall()
        premiere_entreprise = db.execute("SELECT id FROM entreprises ORDER BY id LIMIT 1").fetchone()
        mois_courant = datetime.utcnow().strftime("%Y-%m")
        db.execute("DROP TABLE charges_fixes")
        db.execute(
            """CREATE TABLE charges_fixes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
                mois TEXT NOT NULL,
                nom TEXT NOT NULL,
                montant REAL NOT NULL DEFAULT 0
            )"""
        )
        if premiere_entreprise is not None:
            for ancienne in anciennes_charges:
                db.execute(
                    "INSERT INTO charges_fixes (entreprise_id, mois, nom, montant) VALUES (?, ?, ?, ?)",
                    (premiere_entreprise["id"], mois_courant, ancienne["nom"], ancienne["montant"]),
                )

    # Charges fixes reportées d'un mois sur l'autre : celles déjà saisies sont considérées comme mensuelles.
    colonnes_charges = {row["name"] for row in db.execute("PRAGMA table_info(charges_fixes)")}
    if colonnes_charges and "recurrente" not in colonnes_charges:
        db.execute("ALTER TABLE charges_fixes ADD COLUMN recurrente INTEGER NOT NULL DEFAULT 1")
    if colonnes_charges and "sans_tva" not in colonnes_charges:  # emprunt, assurance… : montant compté tel quel
        db.execute("ALTER TABLE charges_fixes ADD COLUMN sans_tva INTEGER NOT NULL DEFAULT 0")

    # Avis Google : passage d'un simple compteur mensuel saisi par l'admin à des fiches
    # individuelles (nom du client, vendeur/acheteur, dossier lié) ajoutées par le
    # commercial ou l'admin. L'ancienne table ne contenait qu'un nombre — sans nom ni
    # dossier associé, impossible à convertir en fiche détaillée — mais elle contenait
    # de vraies données (pas de simples zéros de test) : on la renomme donc en table
    # "legacy" conservée telle quelle plutôt que de la supprimer, pour que les mois déjà
    # écoulés gardent exactement le nombre d'avis déjà utilisé dans leurs commissions.
    # Seuls les mois à partir de maintenant utilisent la nouvelle table structurée (voir
    # avis_obtenus_mensuel) — le mois en cours au moment de la migration doit donc être
    # ressaisi via la nouvelle interface s'il contenait déjà des avis.
    colonnes_avis = {row["name"] for row in db.execute("PRAGMA table_info(avis_google)")}
    if colonnes_avis and "dossier_id" not in colonnes_avis:
        # avis_google_legacy existe déjà (vide) depuis le SCHEMA exécuté juste avant :
        # on la supprime pour faire place à l'ancienne table, qui contient les vraies
        # données à conserver.
        db.execute("DROP TABLE IF EXISTS avis_google_legacy")
        db.execute("ALTER TABLE avis_google RENAME TO avis_google_legacy")
        db.execute(
            """CREATE TABLE avis_google (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dossier_id INTEGER NOT NULL REFERENCES dossiers(id),
                commercial_id INTEGER NOT NULL REFERENCES commerciaux(id),
                nom_client TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('vendeur', 'acheteur')),
                cree_le TEXT NOT NULL,
                UNIQUE(dossier_id, role)
            )"""
        )

    schema_commerciaux = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'commerciaux'"
    ).fetchone()[0]
    if "taux REAL NOT NULL" in schema_commerciaux:
        db.executescript(
            """
            CREATE TABLE commerciaux_nouveau (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nom TEXT NOT NULL,
                entreprise_id INTEGER NOT NULL REFERENCES entreprises(id),
                taux REAL,
                actif INTEGER NOT NULL DEFAULT 1
            );
            INSERT INTO commerciaux_nouveau (id, nom, entreprise_id, taux, actif)
                SELECT id, nom, entreprise_id, taux, actif FROM commerciaux;
            DROP TABLE commerciaux;
            ALTER TABLE commerciaux_nouveau RENAME TO commerciaux;
            """
        )


def init_db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.commit()
    # BEGIN IMMEDIATE prend le verrou d'écriture dès le début de la transaction : gunicorn
    # démarre plusieurs workers en même temps et chacun appelle init_db() sur la même base —
    # sans ça, chacun vérifierait "colonne/compte absent ?" en parallèle avant qu'aucun n'ait
    # écrit, et tenterait la même migration ou le même seed en double (ALTER TABLE en double →
    # "duplicate column name", ou double création du compte admin → UNIQUE constraint failed).
    # Ici, tout ce qui est check-then-write est regroupé sous un seul verrou, donc sérialisé.
    db.execute("BEGIN IMMEDIATE")
    migrer_db(db)
    for categorie in ("call_center", "leads_meta"):
        db.execute(
            "INSERT OR IGNORE INTO tarifs_refacturation (categorie, prix_unitaire) VALUES (?, 0)",
            (categorie,),
        )
    already_seeded = db.execute("SELECT COUNT(*) FROM entreprises").fetchone()[0] > 0
    if not already_seeded:
        seed(db)
    db.commit()
    db.close()


def seed(db):
    entreprises = [
        ("Norda Bâtiment", "#E8A33D"),
        ("Lumis Énergie", "#4FD1C5"),
        ("Verrel Distribution", "#C58AF0"),
    ]
    db.executemany("INSERT INTO entreprises (nom, couleur) VALUES (?, ?)", entreprises)
    ent_ids = [r[0] for r in db.execute("SELECT id FROM entreprises ORDER BY id")]

    commerciaux = [
        ("Awa Diallo", ent_ids[0], 0.08, "awa.diallo"),
        ("Marc Lefèvre", ent_ids[0], 0.07, "marc.lefevre"),
        ("Julie Rambert", ent_ids[1], 0.10, "julie.rambert"),
        ("Karim Belhadj", ent_ids[2], 0.06, "karim.belhadj"),
    ]
    commercial_ids = {}
    for nom, ent_id, taux, identifiant in commerciaux:
        cur = db.execute(
            "INSERT INTO commerciaux (nom, entreprise_id, taux) VALUES (?, ?, ?)",
            (nom, ent_id, taux),
        )
        commercial_ids[identifiant] = cur.lastrowid
        db.execute(
            "INSERT INTO utilisateurs (identifiant, password_hash, role, commercial_id) VALUES (?, ?, 'commercial', ?)",
            (identifiant, generate_password_hash("commercial123", method="pbkdf2:sha256"), cur.lastrowid),
        )

    db.execute(
        "INSERT INTO utilisateurs (identifiant, password_hash, role, commercial_id) VALUES (?, ?, 'admin', NULL)",
        ("admin", generate_password_hash("admin123", method="pbkdf2:sha256")),
    )

    ventes = [
        (commercial_ids["awa.diallo"], "2026-07-03", "M. Beaumont", "Peugeot 3008", "EF-482-GT", 15200, 18400, 1200),
        (commercial_ids["awa.diallo"], "2026-07-14", "Ateliers du Nord", "Renault Trafic", "AB-113-CD", 8100, 9200, 650),
        (commercial_ids["marc.lefevre"], "2026-07-08", "Mme Ferran", "BMW Série 3", "GH-905-JK", 23800, 26500, 1800),
        (commercial_ids["julie.rambert"], "2026-07-11", "EcoVolt Sarl", "Tesla Model 3", "LM-227-NO", 37500, 41200, 2400),
        (commercial_ids["julie.rambert"], "2026-07-22", "Résidence Les Tilleuls", "Citroën C3", "PQ-664-RS", 13900, 15800, 900),
        (commercial_ids["karim.belhadj"], "2026-07-18", "Distri Ouest", "Ford Transit", "TU-338-VW", 10800, 12300, 780),
    ]
    db.executemany(
        """INSERT INTO dossiers
           (commercial_id, date, client, voiture, plaque, garantie_achat, garantie_prix_vendu, mandat_total)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ventes,
    )


# ---------- Protection contre les tentatives répétées ----------

FENETRE_TENTATIVES_MINUTES = 15


def trop_de_tentatives(db, action, identifiant, seuil_identifiant, seuil_ip):
    limite = (datetime.utcnow() - timedelta(minutes=FENETRE_TENTATIVES_MINUTES)).isoformat()
    ip = request.remote_addr or "inconnue"

    if identifiant:
        n = db.execute(
            "SELECT COUNT(*) FROM tentatives WHERE action = ? AND identifiant = ? AND reussi = 0 AND horodatage > ?",
            (action, identifiant, limite),
        ).fetchone()[0]
        if n >= seuil_identifiant:
            return True

    n_ip = db.execute(
        "SELECT COUNT(*) FROM tentatives WHERE action = ? AND ip = ? AND reussi = 0 AND horodatage > ?",
        (action, ip, limite),
    ).fetchone()[0]
    return n_ip >= seuil_ip


def enregistrer_tentative(db, action, identifiant, reussi):
    ip = request.remote_addr or "inconnue"
    db.execute(
        "INSERT INTO tentatives (action, identifiant, ip, reussi, horodatage) VALUES (?, ?, ?, ?, ?)",
        (action, identifiant, ip, 1 if reussi else 0, datetime.utcnow().isoformat()),
    )
    # Ménage discret : évite que la table ne grossisse indéfiniment.
    limite_nettoyage = (datetime.utcnow() - timedelta(hours=24)).isoformat()
    db.execute("DELETE FROM tentatives WHERE horodatage < ?", (limite_nettoyage,))


def reponse_trop_de_tentatives():
    return jsonify(error="Trop de tentatives. Réessayez dans quelques minutes."), 429


# ---------- Auth helpers ----------

def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    db = get_db()
    return db.execute("SELECT * FROM utilisateurs WHERE id = ?", (uid,)).fetchone()


def a_acces_mandats(user):
    """Vrai sauf si l'admin principal a retiré l'accès au suivi mandat à ce compte."""
    return user["acces_mandats"] != 0


@app.before_request
def bloquer_suivi_mandat_sans_acces():
    """Compte sans accès au suivi mandat : aucune donnée de mandat. La liste revient vide (l'appli la
    charge toujours au démarrage, un refus la déconnecterait) ; toute écriture est refusée."""
    if not request.path.startswith("/api/mandats"):
        return None
    user = current_user()
    if user is None or a_acces_mandats(user):
        return None
    if request.method == "GET":
        return jsonify([])
    return jsonify(error="L'accès au suivi mandat a été retiré pour ce compte"), 403


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify(error="Non authentifié"), 401
        g.user = user
        return fn(*args, **kwargs)
    return wrapper


def est_type_admin(user):
    """Admin principal ou admin secondaire : les deux ont les mêmes droits (dossiers, équipe,
    entreprises, tarifs de refacturation, charges fixes, Google, bénéfice…). Seule la gestion des
    comptes admin secondaire reste réservée à l'admin principal (voir admin_complet_requis)."""
    return user["role"] in ("admin", "admin_secondaire")


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify(error="Non authentifié"), 401
        if not est_type_admin(user):
            return jsonify(error="Réservé aux administrateurs"), 403
        g.user = user
        return fn(*args, **kwargs)
    return wrapper


def admin_complet_requis(fn):
    """Comme admin_required, mais exclut l'admin secondaire : réservé à la gestion des comptes
    admin secondaire (créer, lister, retirer), pour qu'un de ces comptes ne puisse jamais en créer
    d'autres ni retirer l'accès de l'admin principal."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify(error="Non authentifié"), 401
        if user["role"] != "admin":
            return jsonify(error="Réservé à l'administrateur principal"), 403
        g.user = user
        return fn(*args, **kwargs)
    return wrapper


def ecriture_requise(fn):
    """Comme login_required, mais bloque le rôle animateur (accès lecture seule)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify(error="Non authentifié"), 401
        if user["role"] == "animateur":
            return jsonify(error="Accès en lecture seule"), 403
        g.user = user
        return fn(*args, **kwargs)
    return wrapper


def peut_tout_voir(user):
    return user["role"] in ("admin", "admin_secondaire", "animateur")


def user_public(user, db):
    # L'ordre et l'état réduit des cartes KPI sont des préférences personnelles :
    # chaque compte (admin, commercial, animateur) a les siennes, stockées sur sa
    # propre ligne.
    kpi_order = json.loads(user["kpi_order"]) if user["kpi_order"] else None
    kpi_reduits = json.loads(user["kpi_reduits"]) if user["kpi_reduits"] else []

    if user["role"] == "admin":
        return {
            "id": user["id"],
            "role": "admin",
            "nom": user["nom"] or "Administrateur",
            "identifiant": user["identifiant"],
            "kpi_order": kpi_order,
            "kpi_reduits": kpi_reduits,
        }
    if user["role"] == "admin_secondaire":
        return {
            "id": user["id"],
            "role": "admin_secondaire",
            "nom": user["nom"] or "Administrateur secondaire",
            "identifiant": user["identifiant"],
            "acces_mandats": a_acces_mandats(user),
            "kpi_order": kpi_order,
            "kpi_reduits": kpi_reduits,
        }
    if user["role"] == "animateur":
        return {
            "id": user["id"],
            "role": "animateur",
            "nom": user["nom"] or "Animateur",
            "identifiant": user["identifiant"],
            "kpi_order": kpi_order,
            "kpi_reduits": kpi_reduits,
        }
    com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (user["commercial_id"],)).fetchone()
    return {
        "id": user["id"],
        "role": "commercial",
        "nom": com["nom"],
        "identifiant": user["identifiant"],
        "commercial_id": com["id"],
        "entreprise_id": com["entreprise_id"],
        "taux": com["taux"],
        "kpi_order": kpi_order,
        "kpi_reduits": kpi_reduits,
    }


# ---------- Routes: auth ----------

@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    identifiant = (data.get("identifiant") or "").strip()
    mot_de_passe = data.get("mot_de_passe") or ""
    db = get_db()

    if trop_de_tentatives(db, "login", identifiant, seuil_identifiant=5, seuil_ip=20):
        return reponse_trop_de_tentatives()

    user = db.execute("SELECT * FROM utilisateurs WHERE identifiant = ?", (identifiant,)).fetchone()
    if user is None or not check_password_hash(user["password_hash"], mot_de_passe):
        enregistrer_tentative(db, "login", identifiant, reussi=False)
        db.commit()
        # On ne note l'identifiant que s'il existe : un mot de passe tapé dans ce champ n'entre pas au journal.
        libelle = f"Échec de connexion sur le compte « {user['identifiant']} »" if user else "Échec de connexion (identifiant inconnu)"
        journal.ecrire(db, None, libelle, "connexion")
        return jsonify(error="Identifiant ou mot de passe incorrect"), 401
    if user["role"] == "commercial":
        com = db.execute("SELECT actif FROM commerciaux WHERE id = ?", (user["commercial_id"],)).fetchone()
        if com is None or not com["actif"]:
            enregistrer_tentative(db, "login", identifiant, reussi=False)
            db.commit()
            return jsonify(error="Ce compte est désactivé"), 403

    enregistrer_tentative(db, "login", identifiant, reussi=True)
    db.commit()
    journal.ecrire(db, user, "s'est connecté", "connexion")
    session.clear()
    session["uid"] = user["id"]
    session.permanent = True
    return jsonify(user_public(user, db))


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


def envoyer_code_recuperation(code, identifiant):
    """Envoi via l'API HTTP de Resend plutôt qu'en SMTP direct : de nombreux hébergeurs
    (dont Railway) bloquent les ports SMTP sortants (587, 465) par défaut pour lutter
    contre le spam — une requête HTTPS classique passe toujours."""
    api_key = parametre_email("RESEND_API_KEY")
    expediteur = parametre_email("RESEND_FROM") or "onboarding@resend.dev"
    admin_recovery_email = parametre_email("ADMIN_RECOVERY_EMAIL")

    if not api_key or not admin_recovery_email:
        raise RuntimeError(
            "L'envoi d'email n'est pas configuré. Remplissez email_config.py (RESEND_API_KEY, "
            "ADMIN_RECOVERY_EMAIL) puis relancez le serveur."
        )

    corps = (
        f"Code de récupération pour le compte « {identifiant} » sur H.S.E Motors : {code}\n\n"
        "Ce code est valable 15 minutes. Si vous n'êtes pas à l'origine de cette demande, ignorez cet email."
    )
    payload = json.dumps(
        {
            "from": expediteur,
            "to": [admin_recovery_email],
            "subject": f"H.S.E Motors — Code de récupération ({identifiant})",
            "text": corps,
        }
    ).encode("utf-8")

    requete = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(requete, timeout=10) as reponse:
            reponse.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Échec de l'envoi de l'email (Resend {e.code}) : {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Échec de l'envoi de l'email : {e.reason}") from e


@app.post("/api/mot-de-passe-oublie")
def demander_code_recuperation():
    data = request.get_json(silent=True) or {}
    identifiant = (data.get("identifiant") or "").strip()
    db = get_db()

    if trop_de_tentatives(db, "mot_de_passe_oublie", identifiant, seuil_identifiant=3, seuil_ip=10):
        return reponse_trop_de_tentatives()

    user = db.execute(
        "SELECT * FROM utilisateurs WHERE identifiant = ? AND role IN ('admin', 'admin_secondaire')", (identifiant,)
    ).fetchone()

    # Réponse identique que le compte existe ou non, pour ne pas révéler les identifiants valides.
    reponse_generique = jsonify(
        ok=True, message="Si ce compte existe, un code de récupération a été envoyé par email."
    )

    enregistrer_tentative(db, "mot_de_passe_oublie", identifiant, reussi=user is not None)
    db.commit()

    if user is None:
        return reponse_generique

    code = f"{secrets.randbelow(1_000_000):06d}"
    expire_le = (datetime.utcnow() + timedelta(minutes=15)).isoformat()
    db.execute(
        "INSERT INTO reinitialisations_mdp (utilisateur_id, code_hash, expire_le) VALUES (?, ?, ?)",
        (user["id"], generate_password_hash(code, method="pbkdf2:sha256"), expire_le),
    )
    db.commit()

    try:
        envoyer_code_recuperation(code, identifiant)
    except Exception as e:
        return jsonify(error=str(e)), 500

    return reponse_generique


@app.post("/api/reinitialiser-mot-de-passe")
def reinitialiser_mot_de_passe():
    data = request.get_json(silent=True) or {}
    identifiant = (data.get("identifiant") or "").strip()
    code = (data.get("code") or "").strip()
    nouveau_mot_de_passe = (data.get("nouveau_mot_de_passe") or "").strip()

    if not nouveau_mot_de_passe:
        return jsonify(error="Le nouveau mot de passe est requis"), 400

    db = get_db()

    if trop_de_tentatives(db, "reinitialiser_mdp", identifiant, seuil_identifiant=5, seuil_ip=15):
        return reponse_trop_de_tentatives()

    user = db.execute(
        "SELECT * FROM utilisateurs WHERE identifiant = ? AND role IN ('admin', 'admin_secondaire')", (identifiant,)
    ).fetchone()
    if user is None:
        enregistrer_tentative(db, "reinitialiser_mdp", identifiant, reussi=False)
        db.commit()
        return jsonify(error="Code invalide ou expiré"), 400

    maintenant = datetime.utcnow().isoformat()
    demandes = db.execute(
        """SELECT * FROM reinitialisations_mdp
           WHERE utilisateur_id = ? AND utilise = 0 AND expire_le > ?
           ORDER BY id DESC""",
        (user["id"], maintenant),
    ).fetchall()

    demande_valide = next((d for d in demandes if check_password_hash(d["code_hash"], code)), None)
    if demande_valide is None:
        enregistrer_tentative(db, "reinitialiser_mdp", identifiant, reussi=False)
        db.commit()
        return jsonify(error="Code invalide ou expiré"), 400

    enregistrer_tentative(db, "reinitialiser_mdp", identifiant, reussi=True)

    db.execute(
        "UPDATE utilisateurs SET password_hash = ? WHERE id = ?",
        (generate_password_hash(nouveau_mot_de_passe, method="pbkdf2:sha256"), user["id"]),
    )
    db.execute("UPDATE reinitialisations_mdp SET utilise = 1 WHERE id = ?", (demande_valide["id"],))
    db.commit()
    journal.ecrire(db, user, "a réinitialisé son mot de passe avec un code reçu par e-mail", "securite")
    return jsonify(ok=True)


@app.get("/api/me")
@login_required
def me():
    return jsonify(user_public(g.user, get_db()))


@app.put("/api/mon-mot-de-passe")
@login_required
def changer_mon_mot_de_passe():
    """Changement de mot de passe en libre-service, réservé aux deux comptes admin
    (le mot de passe des commerciaux et animateurs reste géré par l'admin)."""
    if not est_type_admin(g.user):
        return jsonify(error="Réservé aux administrateurs"), 403

    data = request.get_json(silent=True) or {}
    mot_de_passe_actuel = data.get("mot_de_passe_actuel") or ""
    nouveau_mot_de_passe = (data.get("nouveau_mot_de_passe") or "").strip()

    if not check_password_hash(g.user["password_hash"], mot_de_passe_actuel):
        return jsonify(error="Mot de passe actuel incorrect"), 400
    if len(nouveau_mot_de_passe) < 6:
        return jsonify(error="Le nouveau mot de passe doit faire au moins 6 caractères"), 400

    db = get_db()
    db.execute(
        "UPDATE utilisateurs SET password_hash = ? WHERE id = ?",
        (generate_password_hash(nouveau_mot_de_passe, method="pbkdf2:sha256"), g.user["id"]),
    )
    db.commit()
    return jsonify(ok=True)


@app.put("/api/mon-nom")
@login_required
def changer_mon_nom():
    """Nom affiché (menu, messagerie, filigrane), modifiable par les deux comptes admin. Les commerciaux
    portent le nom de leur fiche commercial, gérée par l'admin."""
    if not est_type_admin(g.user):
        return jsonify(error="Réservé aux administrateurs"), 403
    nom = " ".join(str((request.get_json(silent=True) or {}).get("nom") or "").split())
    if not nom:
        return jsonify(error="Le nom ne peut pas être vide"), 400
    if len(nom) > 60:
        return jsonify(error="Le nom ne peut pas dépasser 60 caractères"), 400
    db = get_db()
    db.execute("UPDATE utilisateurs SET nom = ? WHERE id = ?", (nom, g.user["id"]))
    db.commit()
    return jsonify(user_public(db.execute("SELECT * FROM utilisateurs WHERE id = ?", (g.user["id"],)).fetchone(), db))


@app.put("/api/preferences/kpi-order")
@login_required
def sauvegarder_ordre_kpi():
    data = request.get_json(silent=True) or {}
    ordre = data.get("order")
    if not isinstance(ordre, list) or not all(isinstance(x, str) for x in ordre):
        return jsonify(error="Format d'ordre invalide"), 400

    db = get_db()
    db.execute("UPDATE utilisateurs SET kpi_order = ? WHERE id = ?", (json.dumps(ordre), g.user["id"]))
    db.commit()
    return jsonify(ok=True, order=ordre)


@app.put("/api/preferences/kpi-reduits")
@login_required
def sauvegarder_kpi_reduits():
    data = request.get_json(silent=True) or {}
    reduits = data.get("reduits")
    if not isinstance(reduits, list) or not all(isinstance(x, str) for x in reduits):
        return jsonify(error="Format invalide"), 400

    db = get_db()
    db.execute("UPDATE utilisateurs SET kpi_reduits = ? WHERE id = ?", (json.dumps(reduits), g.user["id"]))
    db.commit()
    return jsonify(ok=True, reduits=reduits)


# ---------- Routes: entreprises ----------

def entreprise_dict(row, db):
    mois_courant = datetime.utcnow().strftime("%Y-%m")
    ca_ht_brut_mois = ca_ht_brut_mensuel_entreprise(db, row["id"], mois_courant)
    objectif = row["objectif_ca_ht_brut"]
    pourcentage_atteinte = (ca_ht_brut_mois / objectif * 100) if objectif else None
    return {
        "id": row["id"],
        "nom": row["nom"],
        "couleur": row["couleur"],
        "objectif_ca_ht_brut": objectif,
        "ca_ht_brut_mois_courant": ca_ht_brut_mois,
        "pourcentage_atteinte": pourcentage_atteinte,
        "note_google": row["note_google"],
        "nb_avis_google": row["nb_avis_google"],
        "adresse": row["adresse"] or "",
    }


@app.put("/api/entreprises/<int:entreprise_id>/note-google")
@admin_required
def modifier_note_google(entreprise_id):
    """Note moyenne (0 à 5) et nombre total d'avis Google saisis à la main.
    Une valeur vide efface la saisie."""
    db = get_db()
    if not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
        return jsonify(error="Entreprise introuvable"), 404
    data = request.get_json(silent=True) or {}

    brut_note = data.get("note")
    note = None
    if brut_note not in (None, ""):
        try:
            note = float(str(brut_note).replace(",", "."))
        except ValueError:
            return jsonify(error="La note doit être un nombre (ex : 4,8)"), 400
        if not 0 <= note <= 5:
            return jsonify(error="La note doit être comprise entre 0 et 5"), 400
        note = round(note, 2)

    brut_nb = data.get("nb_avis")
    nb_avis = None
    if brut_nb not in (None, ""):
        try:
            nb_avis = int(float(str(brut_nb).replace(",", ".")))
        except ValueError:
            return jsonify(error="Le nombre d'avis doit être un nombre entier"), 400
        if nb_avis < 0:
            return jsonify(error="Le nombre d'avis ne peut pas être négatif"), 400

    db.execute("UPDATE entreprises SET note_google = ?, nb_avis_google = ? WHERE id = ?", (note, nb_avis, entreprise_id))
    db.commit()
    row = db.execute("SELECT * FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone()
    return jsonify(entreprise_dict(row, db))


@app.get("/api/entreprises")
@login_required
def list_entreprises():
    db = get_db()
    rows = db.execute("SELECT * FROM entreprises ORDER BY nom").fetchall()
    return jsonify([entreprise_dict(r, db) for r in rows])


@app.post("/api/entreprises")
@admin_required
def create_entreprise():
    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or "").strip()
    couleur = (data.get("couleur") or "#8B93A1").strip()
    if not nom:
        return jsonify(error="Le nom est requis"), 400
    objectif, erreur = parser_objectif_optionnel(data)
    if erreur:
        return jsonify(error=erreur), 400
    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM entreprises").fetchone()[0]
    if count >= 5:
        return jsonify(error="Limite de 5 entreprises atteinte"), 400
    adresse = (data.get("adresse") or "").strip()[:200]
    cur = db.execute(
        "INSERT INTO entreprises (nom, couleur, objectif_ca_ht_brut, adresse) VALUES (?, ?, ?, ?)",
        (nom, couleur, objectif, adresse or None),
    )
    db.commit()
    row = db.execute("SELECT * FROM entreprises WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(entreprise_dict(row, db)), 201


@app.put("/api/entreprises/<int:entreprise_id>")
@admin_required
def update_entreprise(entreprise_id):
    db = get_db()
    row = db.execute("SELECT * FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone()
    if row is None:
        return jsonify(error="Entreprise introuvable"), 404

    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or row["nom"]).strip()
    couleur = (data.get("couleur") or row["couleur"]).strip()
    if not nom:
        return jsonify(error="Le nom est requis"), 400

    if "objectif_ca_ht_brut" in data:
        objectif, erreur = parser_objectif_optionnel(data)
        if erreur:
            return jsonify(error=erreur), 400
    else:
        objectif = row["objectif_ca_ht_brut"]

    adresse = (data.get("adresse") if "adresse" in data else row["adresse"]) or ""
    adresse = adresse.strip()[:200]
    db.execute(
        "UPDATE entreprises SET nom = ?, couleur = ?, objectif_ca_ht_brut = ?, adresse = ? WHERE id = ?",
        (nom, couleur, objectif, adresse or None, entreprise_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone()
    return jsonify(entreprise_dict(row, db))


# ---------- Routes: commerciaux ----------

SEUIL_TAUX_AUTO = 8000.0
TAUX_AUTO_BAS = 0.20
TAUX_AUTO_HAUT = 0.35

# Bonus avis Google : +5% de commission si le commercial obtient au moins un avis
# par voiture vendue dans le mois. Ne s'applique qu'au taux automatique (20/35%) —
# un taux personnalisé à la main n'en bénéficie pas, l'admin l'ajuste lui-même si besoin.
BONUS_AVIS_GOOGLE = 0.05

# Rétrocommission (ANNEXE 8) : quand un commercial n'a réalisé QUE l'entrée ou QUE la
# sortie du mandat, il touche un taux fixe dédié — basé sur sa propre tranche de CA HT
# net du mois — au lieu du taux 20/35% habituel. Un même commercial qui fait les deux
# reste sur le taux classique : 7,5+12,5=20% et 12,5+22,5=35% retombent d'ailleurs
# exactement sur TAUX_AUTO_BAS/TAUX_AUTO_HAUT.
TAUX_ENTRANT_BAS = 0.075
TAUX_ENTRANT_HAUT = 0.125
TAUX_SORTANT_BAS = 0.125
TAUX_SORTANT_HAUT = 0.225


def total_ht_ligne(row):
    tca = max(0, row["garantie_prix_vendu"] - row["garantie_achat"]) * 18 / 118
    return (
        row["mandat_total"] - row["garantie_achat"] - tca - cash_sentinel_pour(row["date"]) - row["nettoyage"] - row["achat_livraison"]
    ) / 1.2


def dossiers_retrocommission_mensuel(db, commercial_id, mois):
    """Dossiers d'un AUTRE commercial où celui-ci est crédité via une rétrocommission
    (entrant ou sortant seul) ce mois-ci. Compte pour sa valeur pleine, comme un
    dossier propre — voir ANNEXE 8."""
    return db.execute(
        """SELECT d.date, d.garantie_achat, d.garantie_prix_vendu, d.mandat_total, d.nettoyage, d.achat_livraison
           FROM retrocommissions r JOIN dossiers d ON d.id = r.dossier_id
           WHERE r.commercial_id = ? AND substr(d.date, 1, 7) = ?""",
        (commercial_id, mois),
    ).fetchall()


def ca_ht_net_mensuel(db, commercial_id, mois):
    rows = db.execute(
        "SELECT date, garantie_achat, garantie_prix_vendu, mandat_total, nettoyage, achat_livraison FROM dossiers "
        "WHERE commercial_id = ? AND substr(date, 1, 7) = ?",
        (commercial_id, mois),
    ).fetchall()
    total = sum(total_ht_ligne(r) for r in rows)
    total += sum(total_ht_ligne(r) for r in dossiers_retrocommission_mensuel(db, commercial_id, mois))
    return total


def ca_ht_brut_mensuel(db, commercial_id, mois):
    total = db.execute(
        "SELECT COALESCE(SUM(mandat_total), 0) FROM dossiers WHERE commercial_id = ? AND substr(date, 1, 7) = ?",
        (commercial_id, mois),
    ).fetchone()[0]
    return total / 1.2


def ca_ht_brut_mensuel_entreprise(db, entreprise_id, mois):
    total = db.execute(
        """SELECT COALESCE(SUM(d.mandat_total), 0) FROM dossiers d
           JOIN commerciaux c ON c.id = d.commercial_id
           WHERE c.entreprise_id = ? AND substr(d.date, 1, 7) = ?""",
        (entreprise_id, mois),
    ).fetchone()[0]
    return total / 1.2


def nb_voitures_vendues_mensuel(db, commercial_id, mois):
    propres = db.execute(
        "SELECT COUNT(*) FROM dossiers WHERE commercial_id = ? AND substr(date, 1, 7) = ?",
        (commercial_id, mois),
    ).fetchone()[0]
    return propres + len(dossiers_retrocommission_mensuel(db, commercial_id, mois))


def avis_obtenus_mensuel(db, commercial_id, mois):
    """Nombre d'avis Google enregistrés pour ce commercial ce mois-ci. Seuls les mois
    déjà clos AVANT la bascule (mois strictement antérieur au mois courant) lisent
    l'ancien compteur (avis_google_legacy) — ils ont déjà servi au calcul de commissions
    passées, donc leur valeur reste figée. Le mois en cours au moment de la bascule
    (même s'il avait une valeur dans l'ancien compteur) et tous les mois suivants
    comptent exclusivement les fiches individuelles de la nouvelle table : sinon un avis
    déjà comptabilisé dans l'ancien système resterait bloqué pour toujours et masquerait
    les nouvelles fiches ajoutées ce mois-là (voir migrer_db)."""
    if mois < datetime.utcnow().strftime("%Y-%m"):
        legacy = db.execute(
            "SELECT avis_obtenus FROM avis_google_legacy WHERE commercial_id = ? AND mois = ?",
            (commercial_id, mois),
        ).fetchone()
        if legacy is not None:
            return legacy["avis_obtenus"]
    row = db.execute(
        """SELECT COUNT(*) AS n FROM avis_google a JOIN dossiers d ON d.id = a.dossier_id
           WHERE a.commercial_id = ? AND substr(d.date, 1, 7) = ?""",
        (commercial_id, mois),
    ).fetchone()
    return row["n"] if row else 0


def bonus_avis_actif(db, commercial_id, mois):
    """Objectif = 1 avis par voiture vendue dans le mois."""
    objectif = nb_voitures_vendues_mensuel(db, commercial_id, mois)
    if objectif <= 0:
        return False
    return avis_obtenus_mensuel(db, commercial_id, mois) >= objectif


def taux_automatique(db, commercial_id, mois):
    ca = ca_ht_net_mensuel(db, commercial_id, mois)
    base = TAUX_AUTO_HAUT if ca > SEUIL_TAUX_AUTO else TAUX_AUTO_BAS
    if bonus_avis_actif(db, commercial_id, mois):
        base += BONUS_AVIS_GOOGLE
    return base


def taux_effectif(db, com, mois):
    if com["taux"] is not None:
        return com["taux"]
    return taux_automatique(db, com["id"], mois)


def taux_partage(db, commercial_id, mois, role):
    """Taux fixe entrant/sortant (ANNEXE 8), pour un dossier où ce commercial n'a
    réalisé que l'entrée ou que la sortie. Toujours basé sur sa tranche automatique
    (jamais sur un taux personnalisé — il n'y en a pas d'équivalent pour ce barème) et
    profite du même bonus avis Google que le taux classique."""
    ca = ca_ht_net_mensuel(db, commercial_id, mois)
    haut = ca > SEUIL_TAUX_AUTO
    if role == "entrant":
        base = TAUX_ENTRANT_HAUT if haut else TAUX_ENTRANT_BAS
    else:
        base = TAUX_SORTANT_HAUT if haut else TAUX_SORTANT_BAS
    if bonus_avis_actif(db, commercial_id, mois):
        base += BONUS_AVIS_GOOGLE
    return base


def commercial_dict(row, db):
    mois_courant = datetime.utcnow().strftime("%Y-%m")
    ca_ht_brut_mois = ca_ht_brut_mensuel(db, row["id"], mois_courant)
    objectif = row["objectif_ca_ht_brut"]
    pourcentage_atteinte = (ca_ht_brut_mois / objectif * 100) if objectif else None
    objectif_avis = nb_voitures_vendues_mensuel(db, row["id"], mois_courant)
    return {
        "id": row["id"],
        "nom": row["nom"],
        "entreprise_id": row["entreprise_id"],
        "taux": row["taux"],
        "taux_auto": row["taux"] is None,
        "taux_effectif": taux_effectif(db, row, mois_courant),
        "actif": bool(row["actif"]),
        "objectif_ca_ht_brut": objectif,
        "ca_ht_brut_mois_courant": ca_ht_brut_mois,
        "pourcentage_atteinte": pourcentage_atteinte,
        "avis_obtenus_mois_courant": avis_obtenus_mensuel(db, row["id"], mois_courant),
        "objectif_avis_mois_courant": objectif_avis,
        "bonus_avis_actif": bonus_avis_actif(db, row["id"], mois_courant),
    }


@app.get("/api/commerciaux")
@login_required
def list_commerciaux():
    db = get_db()
    if peut_tout_voir(g.user):
        rows = db.execute("SELECT * FROM commerciaux WHERE supprime = 0 ORDER BY nom").fetchall()
    else:
        rows = db.execute("SELECT * FROM commerciaux WHERE id = ?", (g.user["commercial_id"],)).fetchall()
    return jsonify([commercial_dict(r, db) for r in rows])


def parser_taux_optionnel(data):
    """Retourne (taux, erreur). taux est None si absent/vide (mode automatique)."""
    if "taux" not in data or data["taux"] in (None, ""):
        return None, None
    try:
        return float(data["taux"]), None
    except (TypeError, ValueError):
        return None, "Taux invalide"


def parser_objectif_optionnel(data):
    """Retourne (objectif, erreur). objectif est None si absent/vide (pas d'objectif défini)."""
    if "objectif_ca_ht_brut" not in data or data["objectif_ca_ht_brut"] in (None, ""):
        return None, None
    try:
        valeur = float(data["objectif_ca_ht_brut"])
    except (TypeError, ValueError):
        return None, "Objectif invalide"
    if valeur <= 0:
        return None, "Objectif invalide"
    return valeur, None


@app.post("/api/commerciaux")
@admin_required
def create_commercial():
    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or "").strip()
    entreprise_id = data.get("entreprise_id")
    identifiant = (data.get("identifiant") or "").strip()
    mot_de_passe = data.get("mot_de_passe") or ""

    if not nom or not entreprise_id or not identifiant or not mot_de_passe:
        return jsonify(error="Nom, entreprise, identifiant et mot de passe sont requis"), 400

    taux, erreur = parser_taux_optionnel(data)
    if erreur:
        return jsonify(error=erreur), 400
    objectif, erreur = parser_objectif_optionnel(data)
    if erreur:
        return jsonify(error=erreur), 400

    db = get_db()
    if db.execute("SELECT 1 FROM utilisateurs WHERE identifiant = ?", (identifiant,)).fetchone():
        return jsonify(error="Cet identifiant existe déjà"), 400
    if not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
        return jsonify(error="Entreprise inconnue"), 400

    cur = db.execute(
        "INSERT INTO commerciaux (nom, entreprise_id, taux, objectif_ca_ht_brut) VALUES (?, ?, ?, ?)",
        (nom, entreprise_id, taux, objectif),
    )
    commercial_id = cur.lastrowid
    db.execute(
        "INSERT INTO utilisateurs (identifiant, password_hash, role, commercial_id) VALUES (?, ?, 'commercial', ?)",
        (identifiant, generate_password_hash(mot_de_passe, method="pbkdf2:sha256"), commercial_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone()
    return jsonify(commercial_dict(row, db)), 201


@app.put("/api/commerciaux/<int:commercial_id>")
@admin_required
def update_commercial(commercial_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone()
    if row is None:
        return jsonify(error="Commercial introuvable"), 404

    nom = data.get("nom", row["nom"])
    actif = data.get("actif", bool(row["actif"]))
    entreprise_id = data.get("entreprise_id", row["entreprise_id"])

    if "taux" in data:
        taux, erreur = parser_taux_optionnel(data)
        if erreur:
            return jsonify(error=erreur), 400
    else:
        taux = row["taux"]

    if "objectif_ca_ht_brut" in data:
        objectif, erreur = parser_objectif_optionnel(data)
        if erreur:
            return jsonify(error=erreur), 400
    else:
        objectif = row["objectif_ca_ht_brut"]

    if not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
        return jsonify(error="Entreprise inconnue"), 400

    nouveau_mot_de_passe = (data.get("mot_de_passe") or "").strip()

    db.execute(
        "UPDATE commerciaux SET nom = ?, taux = ?, actif = ?, entreprise_id = ?, objectif_ca_ht_brut = ? WHERE id = ?",
        (nom, taux, 1 if actif else 0, entreprise_id, objectif, commercial_id),
    )
    if nouveau_mot_de_passe:
        db.execute(
            "UPDATE utilisateurs SET password_hash = ? WHERE commercial_id = ?",
            (generate_password_hash(nouveau_mot_de_passe, method="pbkdf2:sha256"), commercial_id),
        )
    db.commit()
    row = db.execute("SELECT * FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone()
    return jsonify(commercial_dict(row, db))


@app.delete("/api/commerciaux/<int:commercial_id>")
@admin_required
def delete_commercial(commercial_id):
    """Supprime la fiche du commercial (il disparaît de la liste, ne peut plus se
    connecter, ne peut plus se voir assigner de nouveau dossier) sans toucher à ses
    dossiers existants : leur historique (CA, commissions, export Excel) reste intact
    puisque la ligne commerciaux elle-même n'est pas effacée, seulement masquée."""
    db = get_db()
    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
        return jsonify(error="Commercial introuvable"), 404
    db.execute("UPDATE commerciaux SET supprime = 1, actif = 0 WHERE id = ?", (commercial_id,))
    db.commit()
    return jsonify(ok=True)


# ---------- Routes: animateurs (accès lecture seule, toutes entreprises) ----------

def animateur_dict(row):
    return {"id": row["id"], "identifiant": row["identifiant"], "nom": row["nom"]}


@app.get("/api/animateurs")
@admin_required
def list_animateurs():
    db = get_db()
    rows = db.execute("SELECT * FROM utilisateurs WHERE role = 'animateur' ORDER BY nom").fetchall()
    return jsonify([animateur_dict(r) for r in rows])


@app.post("/api/animateurs")
@admin_required
def create_animateur():
    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or "").strip()
    identifiant = (data.get("identifiant") or "").strip()
    mot_de_passe = data.get("mot_de_passe") or ""

    if not nom or not identifiant or not mot_de_passe:
        return jsonify(error="Nom, identifiant et mot de passe sont requis"), 400

    db = get_db()
    if db.execute("SELECT 1 FROM utilisateurs WHERE identifiant = ?", (identifiant,)).fetchone():
        return jsonify(error="Cet identifiant existe déjà"), 400

    cur = db.execute(
        "INSERT INTO utilisateurs (identifiant, password_hash, role, nom) VALUES (?, ?, 'animateur', ?)",
        (identifiant, generate_password_hash(mot_de_passe, method="pbkdf2:sha256"), nom),
    )
    db.commit()
    row = db.execute("SELECT * FROM utilisateurs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(animateur_dict(row)), 201


# ---------- Routes: comptes admin secondaire (réservé à l'admin principal) ----------
#
# Un admin secondaire a les mêmes droits que l'admin principal, sauf celui de créer ou supprimer ces
# comptes (voir admin_complet_requis). Seul l'admin principal peut le faire, et c'est lui qui
# saisit le mot de passe : il n'est jamais généré ni affiché ailleurs.

IDENTIFIANT_COMPTE_VALIDE = re.compile(r"^[A-Za-z0-9._@-]{3,40}$")
MOT_DE_PASSE_COMPTE_MIN = 8


def admin_secondaire_dict(row):
    return {"id": row["id"], "identifiant": row["identifiant"], "nom": row["nom"], "acces_mandats": a_acces_mandats(row)}


@app.get("/api/admins-secondaires")
@admin_complet_requis
def list_admins_secondaires():
    rows = get_db().execute("SELECT * FROM utilisateurs WHERE role = 'admin_secondaire' ORDER BY nom, identifiant").fetchall()
    return jsonify([admin_secondaire_dict(r) for r in rows])


@app.post("/api/admins-secondaires")
@admin_complet_requis
def create_admin_secondaire():
    data = request.get_json(silent=True) or {}
    nom = " ".join(str(data.get("nom") or "").split())[:60]
    identifiant = str(data.get("identifiant") or "").strip()
    mot_de_passe = data.get("mot_de_passe") or ""
    if not nom or not identifiant or not mot_de_passe:
        return jsonify(error="Nom, identifiant et mot de passe sont requis"), 400
    if not IDENTIFIANT_COMPTE_VALIDE.match(identifiant):
        return jsonify(error="L'identifiant doit faire 3 à 40 caractères (lettres, chiffres, . _ - @), sans espace"), 400
    if not isinstance(mot_de_passe, str) or not MOT_DE_PASSE_COMPTE_MIN <= len(mot_de_passe) <= 200:
        return jsonify(error=f"Le mot de passe doit faire au moins {MOT_DE_PASSE_COMPTE_MIN} caractères"), 400
    db = get_db()
    # Insensible à la casse : « Gestion » et « gestion » seraient confondus à la saisie.
    if db.execute("SELECT 1 FROM utilisateurs WHERE lower(identifiant) = lower(?)", (identifiant,)).fetchone():
        return jsonify(error="Cet identifiant existe déjà"), 400
    cur = db.execute(
        "INSERT INTO utilisateurs (identifiant, password_hash, role, nom) VALUES (?, ?, 'admin_secondaire', ?)",
        (identifiant, generate_password_hash(mot_de_passe, method="pbkdf2:sha256"), nom),
    )
    db.commit()
    return jsonify(admin_secondaire_dict(db.execute("SELECT * FROM utilisateurs WHERE id = ?", (cur.lastrowid,)).fetchone())), 201


@app.put("/api/admins-secondaires/<int:utilisateur_id>")
@admin_complet_requis
def update_admin_secondaire(utilisateur_id):
    """Réglage d'un compte admin secondaire : accès (ou non) à la rubrique Suivi mandat et à ses notifications."""
    db = get_db()
    row = db.execute("SELECT * FROM utilisateurs WHERE id = ? AND role = 'admin_secondaire'", (utilisateur_id,)).fetchone()
    if row is None:
        return jsonify(error="Compte introuvable"), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("acces_mandats"), bool):
        return jsonify(error="acces_mandats doit valoir vrai ou faux"), 400
    db.execute("UPDATE utilisateurs SET acces_mandats = ? WHERE id = ?", (1 if data["acces_mandats"] else 0, utilisateur_id))
    db.commit()
    return jsonify(admin_secondaire_dict(db.execute("SELECT * FROM utilisateurs WHERE id = ?", (utilisateur_id,)).fetchone()))


@app.delete("/api/admins-secondaires/<int:utilisateur_id>")
@admin_complet_requis
def delete_admin_secondaire(utilisateur_id):
    """Retire l'accès : le compte est supprimé et ses sessions ouvertes cessent aussitôt de fonctionner."""
    db = get_db()
    row = db.execute("SELECT * FROM utilisateurs WHERE id = ? AND role = 'admin_secondaire'", (utilisateur_id,)).fetchone()
    if row is None:
        return jsonify(error="Compte introuvable"), 404
    db.execute("DELETE FROM reinitialisations_mdp WHERE utilisateur_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM push_abonnements WHERE utilisateur_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM messages WHERE expediteur_id = ? OR destinataire_id = ?", (utilisateur_id, utilisateur_id))
    db.execute("DELETE FROM retours_suivi WHERE destinataire_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM assistant_connexions WHERE utilisateur_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM recaps_assistant WHERE utilisateur_id = ?", (utilisateur_id,))
    db.execute("DELETE FROM utilisateurs WHERE id = ?", (utilisateur_id,))
    db.commit()
    return jsonify(ok=True)


# ---------- Routes: suivi des ventes (admin et admin secondaire uniquement) ----------
#
# Tableau de suivi, entreprise par entreprise puis commercial par commercial : chaque dossier saisi par
# un commercial y apparaît tout seul (voiture, plaque, client, frais inter, moyen de paiement, total) ;
# les autres colonnes (encaissement CashSentinel, drive, factures) sont complétées à la main par l'admin.

# Colonnes « Documents acheteur » / « Documents vendeur » (nommées drive_* en base) : liste Complet / Incomplet.
SUIVI_CHAMPS_DOCUMENTS = ("drive_acheteur", "drive_vendeur")
SUIVI_DOCUMENTS = ("", "Complet", "Incomplet")
SUIVI_CHAMPS_FAIT = ("facture_inter", "facture_presta", "facture_com")  # simple case « fait » : "Oui" ou vide
SUIVI_FAIT = ("", "Oui")
SUIVI_CHAMPS_TEXTE = ("manquant_acheteur", "manquant_vendeur")
SUIVI_CHAMPS_DATE = ("date_encaissement", "date_cashsentinel")
SUIVI_CHAMPS_MONTANT = ("montant_cashsentinel", "frais_cashsentinel")
SUIVI_TEXTE_MAX = 2000  # « Manquant » : liste de documents, plusieurs lignes possibles
SUIVI_CHAMPS = SUIVI_CHAMPS_DATE + SUIVI_CHAMPS_MONTANT + SUIVI_CHAMPS_TEXTE + SUIVI_CHAMPS_DOCUMENTS + SUIVI_CHAMPS_FAIT


def ligne_suivi_dict(d, suivi, nb_commentaires=0):
    return {
        "dossier_id": d["id"],
        "nb_commentaires": nb_commentaires,
        "date_dossier": d["date"],
        "voiture": d["voiture"],
        "plaque": d["plaque"] or "",
        "client": d["client"],
        "frais_inter": d["frais_intermediation"],
        "moyen_paiement": d["moyen_paiement"],
        # « Livré » est déclaré par le commercial sur son dossier : le suivi ne fait que l'afficher.
        "livre": bool(d["livre"]),
        # Montant total TTC = frais d'intermédiation du dossier + montant CashSentinel saisi (vide = 0).
        "montant_total_ttc": round(d["frais_intermediation"] + ((suivi["montant_cashsentinel"] or 0) if suivi else 0), 2),
        **{c: (suivi[c] if suivi else None) for c in SUIVI_CHAMPS_MONTANT},
        **{c: (suivi[c] if suivi else "") for c in SUIVI_CHAMPS_DATE + SUIVI_CHAMPS_TEXTE + SUIVI_CHAMPS_DOCUMENTS + SUIVI_CHAMPS_FAIT},
    }


@app.get("/api/suivi-ventes")
@admin_required
def get_suivi_ventes():
    db = get_db()
    suivis = {r["dossier_id"]: r for r in db.execute("SELECT * FROM suivi_ventes").fetchall()}
    nb_commentaires = {r["dossier_id"]: r["n"] for r in db.execute("SELECT dossier_id, COUNT(*) AS n FROM suivi_commentaires GROUP BY dossier_id").fetchall()}
    dossiers = {}
    for d in db.execute("SELECT * FROM dossiers ORDER BY date ASC, id ASC").fetchall():
        dossiers.setdefault(d["commercial_id"], []).append(d)
    resultat = []
    for ent in db.execute("SELECT * FROM entreprises ORDER BY id").fetchall():
        commerciaux = []
        for com in db.execute("SELECT * FROM commerciaux WHERE entreprise_id = ? ORDER BY nom", (ent["id"],)).fetchall():
            lignes = dossiers.get(com["id"], [])
            if not com["actif"] and not lignes:
                continue  # commercial parti et sans aucun dossier : rien à suivre
            commerciaux.append({
                "id": com["id"],
                "nom": com["nom"],
                "actif": bool(com["actif"]),
                "lignes": [ligne_suivi_dict(d, suivis.get(d["id"]), nb_commentaires.get(d["id"], 0)) for d in lignes],
            })
        resultat.append({"id": ent["id"], "nom": ent["nom"], "couleur": ent["couleur"], "commerciaux": commerciaux})
    return jsonify(resultat)


@app.put("/api/suivi-ventes/<int:dossier_id>")
@admin_required
def update_suivi_vente(dossier_id):
    db = get_db()
    dossier = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    if dossier is None:
        return jsonify(error="Dossier introuvable"), 404
    data = request.get_json(silent=True) or {}
    inconnus = [k for k in data if k not in SUIVI_CHAMPS]
    if inconnus:
        return jsonify(error=f"Champ inconnu : {inconnus[0]}"), 400

    valeurs = {}
    for champ, valeur in data.items():
        if champ in SUIVI_CHAMPS_DOCUMENTS:
            if valeur not in SUIVI_DOCUMENTS:
                return jsonify(error="Valeur invalide (Complet, Incomplet ou vide)"), 400
            valeurs[champ] = valeur
        elif champ in SUIVI_CHAMPS_FAIT:
            if valeur not in SUIVI_FAIT:
                return jsonify(error="Valeur invalide (fait ou vide)"), 400
            valeurs[champ] = valeur
        elif champ in SUIVI_CHAMPS_TEXTE:
            texte = (valeur or "").strip() if isinstance(valeur, str) or valeur is None else None
            if texte is None or len(texte) > SUIVI_TEXTE_MAX:
                return jsonify(error=f"Texte trop long ({SUIVI_TEXTE_MAX} caractères maximum)"), 400
            valeurs[champ] = texte
        elif champ in SUIVI_CHAMPS_DATE:
            if valeur in (None, ""):
                valeurs[champ] = ""
            else:
                try:
                    valeurs[champ] = date.fromisoformat(valeur).isoformat() if isinstance(valeur, str) else None
                except ValueError:
                    valeurs[champ] = None
                if valeurs[champ] is None:
                    return jsonify(error="Date invalide"), 400
        elif champ in SUIVI_CHAMPS_MONTANT:
            if valeur in (None, ""):
                valeurs[champ] = None
            else:
                try:
                    montant = float(valeur)
                except (TypeError, ValueError):
                    return jsonify(error="Montant invalide"), 400
                if not (0 <= montant < 10_000_000) or montant != montant:
                    return jsonify(error="Montant invalide"), 400
                valeurs[champ] = montant

    notification = None
    if valeurs:
        avant = db.execute("SELECT * FROM suivi_ventes WHERE dossier_id = ?", (dossier_id,)).fetchone()
        db.execute("INSERT OR IGNORE INTO suivi_ventes (dossier_id) VALUES (?)", (dossier_id,))
        colonnes = ", ".join(f"{c} = ?" for c in valeurs)
        db.execute(f"UPDATE suivi_ventes SET {colonnes} WHERE dossier_id = ?", (*valeurs.values(), dossier_id))
        apres = db.execute("SELECT * FROM suivi_ventes WHERE dossier_id = ?", (dossier_id,)).fetchone()
        try:
            notification = notifier_documents_dossier(db, dossier, avant, apres)
        except Exception:  # une notification ratée ne doit jamais empêcher d'enregistrer le suivi
            app.logger.exception("Échec de la notification d'état des documents")
        db.commit()
    if notification:
        envoyer_push_dossier_apres_enregistrement(notification)
    suivi = db.execute("SELECT * FROM suivi_ventes WHERE dossier_id = ?", (dossier_id,)).fetchone()
    nb = db.execute("SELECT COUNT(*) FROM suivi_commentaires WHERE dossier_id = ?", (dossier_id,)).fetchone()[0]
    return jsonify(ligne_suivi_dict(dossier, suivi, nb))


@app.get("/api/suivi-ventes/<int:dossier_id>/commentaires")
@admin_required
def get_commentaires_suivi(dossier_id):
    """Commentaires laissés par le commercial sur ce dossier, du plus ancien au plus récent."""
    lignes = get_db().execute(
        "SELECT id, auteur, texte, cree_le FROM suivi_commentaires WHERE dossier_id = ? ORDER BY cree_le ASC, id ASC", (dossier_id,)
    ).fetchall()
    return jsonify([{"id": r["id"], "auteur": r["auteur"], "texte": r["texte"], "cree_le": r["cree_le"]} for r in lignes])


# ---------- Routes: dossiers ----------

CASH_SENTINEL = 43.20
# Nouveau tarif Cash Sentinel, applicable aux dossiers datés à partir du 01/11/2026 ;
# les dossiers antérieurs gardent l'ancien tarif (CASH_SENTINEL).
CASH_SENTINEL_NOUVEAU = 41.40
CASH_SENTINEL_DATE_CHANGEMENT = "2026-11-01"


def cash_sentinel_pour(date):
    """Coût Cash Sentinel applicable à un dossier selon sa date (AAAA-MM-JJ)."""
    return CASH_SENTINEL_NOUVEAU if date >= CASH_SENTINEL_DATE_CHANGEMENT else CASH_SENTINEL


def dossier_dict(row, com, ent, db):
    tca = max(0, row["garantie_prix_vendu"] - row["garantie_achat"]) * 18 / 118
    total_ht = (
        row["mandat_total"] - row["garantie_achat"] - tca - cash_sentinel_pour(row["date"]) - row["nettoyage"] - row["achat_livraison"]
    ) / 1.2
    mois = row["date"][:7]
    role_commercial = row["role_commercial"]

    if role_commercial == "les_deux":
        taux = taux_effectif(db, com, mois)
    else:
        taux = taux_partage(db, com["id"], mois, role_commercial)
    commission = total_ht * taux

    retro_row = db.execute("SELECT * FROM retrocommissions WHERE dossier_id = ?", (row["id"],)).fetchone()
    retrocommission = None
    if retro_row is not None:
        retro_com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (retro_row["commercial_id"],)).fetchone()
        retro_taux = taux_partage(db, retro_row["commercial_id"], mois, retro_row["role"])
        retrocommission = {
            "commercial_id": retro_row["commercial_id"],
            "commercial_nom": retro_com["nom"] if retro_com else "—",
            "role": retro_row["role"],
            "commission": total_ht * retro_taux,
        }

    return {
        "id": row["id"],
        "commercial_id": row["commercial_id"],
        "commercial_nom": com["nom"],
        "entreprise_id": ent["id"],
        "entreprise_nom": ent["nom"],
        "entreprise_couleur": ent["couleur"],
        "date": row["date"],
        "client": row["client"],
        "voiture": row["voiture"],
        "plaque": row["plaque"],
        "garantie_achat": row["garantie_achat"],
        "garantie_prix_vendu": row["garantie_prix_vendu"],
        "mandat_total": row["mandat_total"],
        "frais_intermediation": row["frais_intermediation"],
        "nettoyage": row["nettoyage"],
        "commission_agence": row["commission_agence"],
        "achat_livraison": row["achat_livraison"],
        "vente_livraison": row["vente_livraison"],
        "moyen_paiement": row["moyen_paiement"],
        "livre": bool(row["livre"]),
        "tca": tca,
        "cash_sentinel": cash_sentinel_pour(row["date"]),
        "total_ht": total_ht,
        "role_commercial": role_commercial,
        "retrocommission": retrocommission,
        "commission": commission,
    }


def enrich(db, rows):
    result = []
    for row in rows:
        com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (row["commercial_id"],)).fetchone()
        ent = db.execute("SELECT * FROM entreprises WHERE id = ?", (com["entreprise_id"],)).fetchone()
        result.append(dossier_dict(row, com, ent, db))
    return result


@app.get("/api/dossiers")
@login_required
def list_dossiers():
    db = get_db()
    if peut_tout_voir(g.user):
        entreprise_id = request.args.get("entreprise_id")
        if entreprise_id and entreprise_id != "toutes":
            rows = db.execute(
                """SELECT d.* FROM dossiers d
                   JOIN commerciaux c ON c.id = d.commercial_id
                   WHERE c.entreprise_id = ? ORDER BY d.date DESC""",
                (entreprise_id,),
            ).fetchall()
        else:
            rows = db.execute("SELECT * FROM dossiers ORDER BY date DESC").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM dossiers WHERE commercial_id = ? ORDER BY date DESC",
            (g.user["commercial_id"],),
        ).fetchall()
    return jsonify(enrich(db, rows))


def resolve_commercial_id(data):
    if est_type_admin(g.user):
        commercial_id = data.get("commercial_id")
        if not commercial_id:
            return None, (jsonify(error="commercial_id requis"), 400)
        return commercial_id, None
    return g.user["commercial_id"], None


def mandat_total_calcule(frais_intermediation, commission_agence, garantie_prix_vendu, vente_livraison):
    """Le mandat total n'est plus saisi : c'est la somme de ces montants."""
    return frais_intermediation + commission_agence + garantie_prix_vendu + vente_livraison


MOYENS_PAIEMENT_VALIDES = ("CB", "Virement bancaire", "Lien de paiement")


def parser_moyen_paiement(data, frais_intermediation):
    """Retourne (moyen_paiement, erreur). Obligatoire dès qu'il y a des frais
    d'intermédiation à payer ; facultatif sinon (chaîne vide)."""
    moyen = (data.get("moyen_paiement") or "").strip()
    if moyen and moyen not in MOYENS_PAIEMENT_VALIDES:
        return None, "Moyen de paiement invalide"
    if not moyen and frais_intermediation > 0:
        return None, "Moyen de paiement requis dès qu'il y a des frais d'intermédiation"
    return moyen, None


def parser_role_et_retrocommission(data, commercial_id, db):
    """Valide le rôle du commercial du dossier et, si le mandat est partagé, la
    rétrocommission (l'autre commercial + son rôle, forcément complémentaire).
    Retourne (role_commercial, retro_commercial_id, retro_role, erreur) — erreur est
    None si tout est valide, sinon un tuple (réponse jsonify, code) à retourner tel quel."""
    role_commercial = data.get("role_commercial", "les_deux")
    if role_commercial not in ("les_deux", "entrant", "sortant"):
        return None, None, None, (jsonify(error="Rôle invalide"), 400)

    if role_commercial == "les_deux":
        return role_commercial, None, None, None

    retro = data.get("retrocommission") or {}
    retro_commercial_id = retro.get("commercial_id")
    retro_role = retro.get("role")
    role_oppose = "sortant" if role_commercial == "entrant" else "entrant"

    if not retro_commercial_id:
        return None, None, None, (jsonify(error="Rétrocommission : commercial requis"), 400)
    if retro_role != role_oppose:
        return None, None, None, (jsonify(error="Rôle de rétrocommission incohérent"), 400)
    if int(retro_commercial_id) == int(commercial_id):
        return None, None, None, (jsonify(error="La rétrocommission doit concerner un autre commercial"), 400)
    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (retro_commercial_id,)).fetchone():
        return None, None, None, (jsonify(error="Commercial de rétrocommission inconnu"), 400)

    return role_commercial, retro_commercial_id, retro_role, None


def sauvegarder_retrocommission(db, dossier_id, retro_commercial_id, retro_role):
    """Remplace la rétrocommission éventuelle d'un dossier (au plus une par dossier)."""
    db.execute("DELETE FROM retrocommissions WHERE dossier_id = ?", (dossier_id,))
    if retro_commercial_id is not None:
        db.execute(
            "INSERT INTO retrocommissions (dossier_id, commercial_id, role) VALUES (?, ?, ?)",
            (dossier_id, retro_commercial_id, retro_role),
        )


def inserer_dossier(db, data):
    """Valide et insère un dossier de vente SANS valider la transaction : le commit est fait par
    l'appelant. Retourne (dossier_id, None) ou (None, réponse d'erreur). Partagé entre la création
    d'un dossier et la transformation d'un mandat vendu en dossier (une seule transaction)."""
    commercial_id, err = resolve_commercial_id(data)
    if err:
        return None, err

    client = (data.get("client") or "").strip()
    voiture = (data.get("voiture") or "").strip()
    frais_intermediation = float(data.get("frais_intermediation") or 0)
    commission_agence = float(data.get("commission_agence") or 0)
    garantie_prix_vendu = float(data.get("garantie_prix_vendu") or 0)
    vente_livraison = float(data.get("vente_livraison") or 0)
    mandat_total = mandat_total_calcule(frais_intermediation, commission_agence, garantie_prix_vendu, vente_livraison)
    if not client or not voiture or mandat_total <= 0:
        return None, (jsonify(error="Client, voiture et mandat total (>0) sont requis"), 400)

    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
        return None, (jsonify(error="Commercial inconnu"), 400)

    role_commercial, retro_commercial_id, retro_role, erreur = parser_role_et_retrocommission(data, commercial_id, db)
    if erreur:
        return None, erreur

    moyen_paiement, erreur_moyen = parser_moyen_paiement(data, frais_intermediation)
    if erreur_moyen:
        return None, (jsonify(error=erreur_moyen), 400)

    cur = db.execute(
        """INSERT INTO dossiers
           (commercial_id, date, client, voiture, plaque, garantie_achat, garantie_prix_vendu, mandat_total, frais_intermediation, nettoyage, commission_agence, achat_livraison, vente_livraison, role_commercial, moyen_paiement)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            commercial_id,
            data.get("date") or str(date.today()),
            client,
            voiture,
            (data.get("plaque") or "").strip().upper(),
            float(data.get("garantie_achat") or 0),
            garantie_prix_vendu,
            mandat_total,
            frais_intermediation,
            float(data.get("nettoyage") or 0),
            commission_agence,
            float(data.get("achat_livraison") or 0),
            vente_livraison,
            role_commercial,
            moyen_paiement,
        ),
    )
    sauvegarder_retrocommission(db, cur.lastrowid, retro_commercial_id, retro_role)
    return cur.lastrowid, None


@app.post("/api/dossiers")
@ecriture_requise
def create_dossier():
    db = get_db()
    dossier_id, erreur = inserer_dossier(db, request.get_json(silent=True) or {})
    if erreur:
        return erreur
    db.commit()
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    return jsonify(enrich(db, [row])[0]), 201


def load_dossier_for_user(db, dossier_id):
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    if row is None:
        return None
    if not est_type_admin(g.user) and row["commercial_id"] != g.user["commercial_id"]:
        return None
    return row


@app.put("/api/dossiers/<int:dossier_id>")
@ecriture_requise
def update_dossier(dossier_id):
    db = get_db()
    row = load_dossier_for_user(db, dossier_id)
    if row is None:
        return jsonify(error="Dossier introuvable"), 404

    data = request.get_json(silent=True) or {}
    commercial_id = row["commercial_id"]
    if est_type_admin(g.user) and data.get("commercial_id"):
        commercial_id = data["commercial_id"]
        if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
            return jsonify(error="Commercial inconnu"), 400
    # Comme à la création : un dossier ne peut pas se retrouver sans client ni voiture.
    if not (data.get("client", row["client"]) or "").strip() or not (data.get("voiture", row["voiture"]) or "").strip():
        return jsonify(error="Le client et la voiture sont requis"), 400

    frais_intermediation = float(data.get("frais_intermediation", row["frais_intermediation"]) or 0)
    commission_agence = float(data.get("commission_agence", row["commission_agence"]) or 0)
    garantie_prix_vendu = float(data.get("garantie_prix_vendu", row["garantie_prix_vendu"]) or 0)
    vente_livraison = float(data.get("vente_livraison", row["vente_livraison"]) or 0)
    mandat_total = mandat_total_calcule(frais_intermediation, commission_agence, garantie_prix_vendu, vente_livraison)

    data.setdefault("role_commercial", row["role_commercial"])
    role_commercial, retro_commercial_id, retro_role, erreur = parser_role_et_retrocommission(data, commercial_id, db)
    if erreur:
        return erreur

    data.setdefault("moyen_paiement", row["moyen_paiement"])
    moyen_paiement, erreur_moyen = parser_moyen_paiement(data, frais_intermediation)
    if erreur_moyen:
        return jsonify(error=erreur_moyen), 400

    db.execute(
        """UPDATE dossiers SET commercial_id = ?, date = ?, client = ?, voiture = ?, plaque = ?,
           garantie_achat = ?, garantie_prix_vendu = ?, mandat_total = ?, frais_intermediation = ?, nettoyage = ?,
           commission_agence = ?, achat_livraison = ?, vente_livraison = ?, role_commercial = ?, moyen_paiement = ? WHERE id = ?""",
        (
            commercial_id,
            data.get("date", row["date"]),
            (data.get("client", row["client"]) or "").strip(),
            (data.get("voiture", row["voiture"]) or "").strip(),
            (data.get("plaque", row["plaque"]) or "").strip().upper(),
            float(data.get("garantie_achat", row["garantie_achat"]) or 0),
            garantie_prix_vendu,
            mandat_total,
            frais_intermediation,
            float(data.get("nettoyage", row["nettoyage"]) or 0),
            commission_agence,
            float(data.get("achat_livraison", row["achat_livraison"]) or 0),
            vente_livraison,
            role_commercial,
            moyen_paiement,
            dossier_id,
        ),
    )
    sauvegarder_retrocommission(db, dossier_id, retro_commercial_id, retro_role)
    db.commit()
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    return jsonify(enrich(db, [row])[0])


@app.delete("/api/dossiers/<int:dossier_id>")
@ecriture_requise
def delete_dossier(dossier_id):
    db = get_db()
    row = load_dossier_for_user(db, dossier_id)
    if row is None:
        return jsonify(error="Dossier introuvable"), 404
    db.execute("DELETE FROM retrocommissions WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM avis_google WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM suivi_ventes WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM notifications WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM retours_suivi WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM suivi_commentaires WHERE dossier_id = ?", (dossier_id,))
    db.execute("DELETE FROM dossiers WHERE id = ?", (dossier_id,))
    db.commit()
    return jsonify(ok=True)


@app.put("/api/dossiers/<int:dossier_id>/livre")
@ecriture_requise
def basculer_livre_dossier(dossier_id):
    """Bascule uniquement le statut « livré » — une route dédiée, séparée de la mise à
    jour complète du dossier, pour ne jamais risquer d'entraîner la validation de la
    rétrocommission (obligatoire dès que role_commercial != "les_deux") juste pour
    cocher une case."""
    db = get_db()
    row = load_dossier_for_user(db, dossier_id)
    if row is None:
        return jsonify(error="Dossier introuvable"), 404
    data = request.get_json(silent=True) or {}
    livre = bool(data.get("livre"))
    db.execute("UPDATE dossiers SET livre = ? WHERE id = ?", (1 if livre else 0, dossier_id))
    db.commit()
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    return jsonify(enrich(db, [row])[0])


@app.put("/api/dossiers/<int:dossier_id>/mois-suivant")
@ecriture_requise
def reporter_dossier_mois_suivant(dossier_id):
    """Décale le dossier au 1er du mois suivant (le véhicule est livré plus tard que
    prévu) — pour qu'il compte dans le CA/la commission du bon mois sans avoir à le
    supprimer et le recréer. Route dédiée, ne touche qu'à la date, pour les mêmes
    raisons que /livre (ne pas déclencher la validation de la rétrocommission)."""
    db = get_db()
    row = load_dossier_for_user(db, dossier_id)
    if row is None:
        return jsonify(error="Dossier introuvable"), 404

    annee, mois = int(row["date"][:4]), int(row["date"][5:7])
    if mois == 12:
        annee, mois = annee + 1, 1
    else:
        mois += 1
    nouvelle_date = f"{annee:04d}-{mois:02d}-01"

    db.execute("UPDATE dossiers SET date = ? WHERE id = ?", (nouvelle_date, dossier_id))
    db.commit()
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    return jsonify(enrich(db, [row])[0])


@app.get("/api/retrocommissions")
@login_required
def list_retrocommissions():
    """Les lignes de rétrocommission créditées à l'utilisateur courant (ou à tout le
    monde pour l'admin/animateur) : le dossier appartient à un AUTRE commercial, mais
    celui-ci touche sa part (entrant ou sortant) — voir ANNEXE 8."""
    db = get_db()
    requete = """SELECT r.id, r.dossier_id, r.commercial_id, r.role,
                        d.date, d.client, d.voiture, d.plaque,
                        d.garantie_achat, d.garantie_prix_vendu, d.mandat_total, d.nettoyage, d.achat_livraison
                 FROM retrocommissions r JOIN dossiers d ON d.id = r.dossier_id"""
    if peut_tout_voir(g.user):
        rows = db.execute(requete + " ORDER BY d.date DESC").fetchall()
    else:
        rows = db.execute(
            requete + " WHERE r.commercial_id = ? ORDER BY d.date DESC", (g.user["commercial_id"],)
        ).fetchall()

    result = []
    for row in rows:
        com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (row["commercial_id"],)).fetchone()
        ent = db.execute("SELECT * FROM entreprises WHERE id = ?", (com["entreprise_id"],)).fetchone() if com else None
        taux = taux_partage(db, row["commercial_id"], row["date"][:7], row["role"])
        result.append(
            {
                "id": row["id"],
                "dossier_id": row["dossier_id"],
                "date": row["date"],
                "client": row["client"],
                "voiture": row["voiture"],
                "plaque": row["plaque"],
                "commercial_id": row["commercial_id"],
                "commercial_nom": com["nom"] if com else "—",
                "entreprise_id": ent["id"] if ent else None,
                "entreprise_nom": ent["nom"] if ent else None,
                "entreprise_couleur": ent["couleur"] if ent else None,
                "role": row["role"],
                "commission": total_ht_ligne(row) * taux,
            }
        )
    return jsonify(result)


# ---------- Routes: avis Google ----------
#
# Chaque avis est une fiche individuelle (nom de la personne, vendeur/acheteur — un
# champ purement informatif, sans impact sur le calcul — rattachée à un dossier), pas
# un simple compteur : le commercial concerné ou l'admin peut en ajouter un. Le mois
# pris en compte pour le bonus est celui du dossier lié, jamais saisi à part.

def dossiers_lies_au_commercial(db, commercial_id):
    """Dossiers sur lesquels un avis peut être rattaché pour ce commercial : les siens
    en propre, ou ceux d'un autre commercial où il est crédité via une rétrocommission."""
    return db.execute(
        """SELECT id FROM dossiers WHERE commercial_id = ?
           UNION
           SELECT dossier_id FROM retrocommissions WHERE commercial_id = ?""",
        (commercial_id, commercial_id),
    ).fetchall()


def avis_dict(row):
    return {
        "id": row["id"],
        "dossier_id": row["dossier_id"],
        "commercial_id": row["commercial_id"],
        "commercial_nom": row["commercial_nom"],
        "entreprise_id": row["entreprise_id"],
        "entreprise_nom": row["entreprise_nom"],
        "entreprise_couleur": row["entreprise_couleur"],
        "date": row["date"],
        "client": row["client"],
        "voiture": row["voiture"],
        "nom_client": row["nom_client"],
        "role": row["role"],
        "cree_le": row["cree_le"],
    }


@app.get("/api/avis")
@login_required
def list_avis():
    db = get_db()
    requete = """SELECT a.id, a.dossier_id, a.commercial_id, a.nom_client, a.role, a.cree_le,
                        c.nom AS commercial_nom, e.id AS entreprise_id, e.nom AS entreprise_nom,
                        e.couleur AS entreprise_couleur, d.date, d.client, d.voiture
                 FROM avis_google a
                 JOIN commerciaux c ON c.id = a.commercial_id
                 JOIN entreprises e ON e.id = c.entreprise_id
                 JOIN dossiers d ON d.id = a.dossier_id"""
    if peut_tout_voir(g.user):
        rows = db.execute(requete + " ORDER BY d.date DESC, a.id DESC").fetchall()
    else:
        rows = db.execute(
            requete + " WHERE a.commercial_id = ? ORDER BY d.date DESC, a.id DESC",
            (g.user["commercial_id"],),
        ).fetchall()
    return jsonify([avis_dict(r) for r in rows])


@app.post("/api/avis")
@ecriture_requise
def create_avis():
    data = request.get_json(silent=True) or {}
    db = get_db()

    commercial_id, err = resolve_commercial_id(data)
    if err:
        return err
    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
        return jsonify(error="Commercial inconnu"), 400

    dossier_id = data.get("dossier_id")
    nom_client = (data.get("nom_client") or "").strip()
    role = data.get("role")

    if not dossier_id or not nom_client or role not in ("vendeur", "acheteur"):
        return jsonify(error="Dossier, nom et rôle (vendeur/acheteur) sont requis"), 400

    dossiers_valides = {r["id"] for r in dossiers_lies_au_commercial(db, commercial_id)}
    if int(dossier_id) not in dossiers_valides:
        return jsonify(error="Ce dossier n'est pas rattaché à ce commercial"), 400

    try:
        cur = db.execute(
            "INSERT INTO avis_google (dossier_id, commercial_id, nom_client, role, cree_le) VALUES (?, ?, ?, ?, ?)",
            (dossier_id, commercial_id, nom_client, role, datetime.utcnow().isoformat()),
        )
    except sqlite3.IntegrityError:
        return jsonify(error="Un avis existe déjà pour ce rôle sur ce dossier"), 400
    db.commit()

    row = db.execute(
        """SELECT a.id, a.dossier_id, a.commercial_id, a.nom_client, a.role, a.cree_le,
                  c.nom AS commercial_nom, e.id AS entreprise_id, e.nom AS entreprise_nom,
                  e.couleur AS entreprise_couleur, d.date, d.client, d.voiture
           FROM avis_google a
           JOIN commerciaux c ON c.id = a.commercial_id
           JOIN entreprises e ON e.id = c.entreprise_id
           JOIN dossiers d ON d.id = a.dossier_id
           WHERE a.id = ?""",
        (cur.lastrowid,),
    ).fetchone()
    return jsonify(avis_dict(row)), 201


@app.delete("/api/avis/<int:avis_id>")
@ecriture_requise
def delete_avis(avis_id):
    db = get_db()
    row = db.execute("SELECT * FROM avis_google WHERE id = ?", (avis_id,)).fetchone()
    if row is None:
        return jsonify(error="Avis introuvable"), 404
    if not est_type_admin(g.user) and row["commercial_id"] != g.user["commercial_id"]:
        return jsonify(error="Avis introuvable"), 404
    db.execute("DELETE FROM avis_google WHERE id = ?", (avis_id,))
    db.commit()
    return jsonify(ok=True)



# ---------- Routes: connexion Google Business Profile (admin principal) ----------
#
# Chaque agence a sa propre fiche Google, détenue par un compte Google différent :
# l'administrateur connecte donc chaque entreprise séparément (une autorisation par
# compte). Les avis récupérés vont dans avis_google_recus, en attente d'attribution.


def adresse_retour_google():
    explicite = os.environ.get("GOOGLE_REDIRECT_URI")
    if explicite:
        return explicite
    base = request.url_root.rstrip("/")
    if "127.0.0.1" not in base and "localhost" not in base:
        base = base.replace("http://", "https://", 1)
    return base + "/api/google/callback"


def connexion_google_dict(entreprise, ligne, nb_avis):
    if ligne is None:
        return {"entreprise_id": entreprise["id"], "entreprise_nom": entreprise["nom"], "connectee": False}
    return {
        "entreprise_id": entreprise["id"],
        "entreprise_nom": entreprise["nom"],
        "connectee": True,
        "email": ligne["email"],
        "lieu_id": ligne["lieu_id"],
        "lieu_nom": ligne["lieu_nom"],
        "lieux": json.loads(ligne["lieux_json"]) if ligne["lieux_json"] else [],
        "derniere_sync": ligne["derniere_sync"],
        "derniere_erreur": ligne["derniere_erreur"],
        "nb_avis": nb_avis,
    }


@app.get("/api/google/connexions")
@admin_required
def list_connexions_google():
    db = get_db()
    resultat = []
    for ent in db.execute("SELECT * FROM entreprises ORDER BY nom").fetchall():
        ligne = db.execute("SELECT * FROM google_connexions WHERE entreprise_id = ?", (ent["id"],)).fetchone()
        nb = db.execute("SELECT COUNT(*) FROM avis_google_recus WHERE entreprise_id = ?", (ent["id"],)).fetchone()[0]
        resultat.append(connexion_google_dict(ent, ligne, nb))
    return jsonify(configure=google_avis.est_configure(), adresse_retour=adresse_retour_google(), connexions=resultat)


@app.get("/api/google/connecter")
@admin_required
def connecter_google():
    if not google_avis.est_configure():
        return jsonify(error="GOOGLE_CLIENT_ID et GOOGLE_CLIENT_SECRET ne sont pas définis sur le serveur"), 400
    db = get_db()
    entreprise_id = request.args.get("entreprise_id", type=int)
    if not entreprise_id or not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
        return jsonify(error="Entreprise inconnue"), 400
    etat = secrets.token_urlsafe(24)
    session["google_oauth"] = {"etat": etat, "entreprise_id": entreprise_id}
    return redirect(google_avis.url_autorisation(adresse_retour_google(), etat))


@app.get("/api/google/callback")
@admin_required
def retour_google():
    attendu = session.pop("google_oauth", None)
    etat = request.args.get("state", "")
    if not attendu or not secrets.compare_digest(attendu["etat"], etat):
        return redirect("/?google=erreur&detail=" + quote("Demande de connexion invalide ou expirée, recommencez."))
    if request.args.get("error"):
        return redirect("/?google=erreur&detail=" + quote("Autorisation refusée côté Google."))

    db = get_db()
    try:
        jetons = google_avis.echanger_code(request.args.get("code", ""), adresse_retour_google())
        if not jetons.get("refresh_token"):
            raise google_avis.ErreurGoogle(
                "autre",
                "Google n'a pas fourni d'autorisation permanente : retirez l'accès de cette application dans "
                "le compte Google concerné, puis recommencez.",
            )
        email = google_avis.email_du_compte(jetons["access_token"])
        google_avis.enregistrer_connexion(db, app.secret_key, attendu["entreprise_id"], jetons["refresh_token"], email)
    except google_avis.ErreurGoogle as e:
        return redirect("/?google=erreur&detail=" + quote(e.message))

    # Le compte est connecté ; la liste des établissements peut échouer tant que Google n'a
    # pas approuvé l'accès à l'API : l'erreur est alors affichée, sans perdre la connexion.
    try:
        google_avis.charger_lieux(db, app.secret_key, attendu["entreprise_id"])
    except google_avis.ErreurGoogle:
        pass
    return redirect("/?google=ok")


def ligne_connexion_ou_404(db, entreprise_id):
    return db.execute("SELECT * FROM google_connexions WHERE entreprise_id = ?", (entreprise_id,)).fetchone()


@app.post("/api/google/connexions/<int:entreprise_id>/lieux")
@admin_required
def recharger_lieux_google(entreprise_id):
    db = get_db()
    if ligne_connexion_ou_404(db, entreprise_id) is None:
        return jsonify(error="Aucune connexion Google pour cette entreprise"), 404
    try:
        lieux = google_avis.charger_lieux(db, app.secret_key, entreprise_id)
    except google_avis.ErreurGoogle as e:
        return jsonify(error=e.message), 502
    return jsonify(ok=True, lieux=lieux)


@app.put("/api/google/connexions/<int:entreprise_id>/lieu")
@admin_required
def choisir_lieu_google(entreprise_id):
    db = get_db()
    ligne = ligne_connexion_ou_404(db, entreprise_id)
    if ligne is None:
        return jsonify(error="Aucune connexion Google pour cette entreprise"), 404
    lieu_id = (request.get_json(silent=True) or {}).get("lieu_id")
    lieux = json.loads(ligne["lieux_json"]) if ligne["lieux_json"] else []
    choisi = next((l for l in lieux if l["id"] == lieu_id), None)
    if choisi is None:
        return jsonify(error="Établissement inconnu"), 400
    db.execute(
        "UPDATE google_connexions SET lieu_id = ?, lieu_nom = ?, derniere_tentative = NULL WHERE entreprise_id = ?",
        (choisi["id"], choisi["nom"], entreprise_id),
    )
    db.commit()
    return jsonify(ok=True)


@app.post("/api/google/connexions/<int:entreprise_id>/synchroniser")
@admin_required
def synchroniser_google(entreprise_id):
    db = get_db()
    try:
        resultat = google_avis.synchroniser(db, app.secret_key, entreprise_id)
    except google_avis.ErreurGoogle as e:
        return jsonify(error=e.message), 502
    return jsonify(ok=True, **resultat)


@app.delete("/api/google/connexions/<int:entreprise_id>")
@admin_required
def deconnecter_google(entreprise_id):
    google_avis.deconnecter(get_db(), app.secret_key, entreprise_id)
    return jsonify(ok=True)


def boucle_synchro_google():
    """Synchronisation quotidienne, sans service externe : chaque worker se réveille
    toutes les heures, reclamer_synchro garantit qu'un seul fait réellement le travail."""
    time.sleep(60)
    while True:
        try:
            db = sqlite3.connect(DB_PATH, timeout=30)
            db.row_factory = sqlite3.Row
            ids = [r["entreprise_id"] for r in db.execute("SELECT entreprise_id FROM google_connexions WHERE lieu_id IS NOT NULL")]
            for entreprise_id in ids:
                if google_avis.reclamer_synchro(db, entreprise_id):
                    try:
                        google_avis.synchroniser(db, app.secret_key, entreprise_id)
                    except google_avis.ErreurGoogle:
                        pass
            db.close()
        except Exception:
            app.logger.exception("Synchronisation Google : erreur inattendue")
        time.sleep(3600)


def demarrer_synchro_google():
    if google_avis.est_configure():
        threading.Thread(target=boucle_synchro_google, daemon=True).start()


# ---------- Routes: refacturation ----------
#
# Suivi mensuel (mois courant uniquement, comme les avis Google) du volume de leads
# par commercial pour Call center et Leads Meta, et du montant Leboncoin. Le nombre
# est saisi par le commercial lui-même ; les montants (prix unitaire des deux
# premières catégories, montant Leboncoin par commercial) sont fixés par l'admin.


def get_tarifs_refacturation(db):
    rows = db.execute("SELECT categorie, prix_unitaire FROM tarifs_refacturation").fetchall()
    return {r["categorie"]: r["prix_unitaire"] for r in rows}


def refacturation_ligne(row, tarifs):
    montant_call_center = row["nombre_call_center"] * tarifs.get("call_center", 0)
    montant_leads_meta = row["nombre_leads_meta"] * tarifs.get("leads_meta", 0)
    return {
        "nombre_call_center": row["nombre_call_center"],
        "nombre_leads_meta": row["nombre_leads_meta"],
        "montant_call_center": montant_call_center,
        "montant_leads_meta": montant_leads_meta,
        "montant_leboncoin": row["montant_leboncoin"],
        "total": montant_call_center + montant_leads_meta + row["montant_leboncoin"],
    }


@app.get("/api/refacturation")
@login_required
def get_refacturation():
    db = get_db()
    mois = datetime.utcnow().strftime("%Y-%m")
    tarifs = get_tarifs_refacturation(db)

    if peut_tout_voir(g.user):
        commerciaux_rows = db.execute("SELECT * FROM commerciaux WHERE supprime = 0 ORDER BY nom").fetchall()
    else:
        commerciaux_rows = db.execute(
            "SELECT * FROM commerciaux WHERE id = ?", (g.user["commercial_id"],)
        ).fetchall()

    vide = {"nombre_call_center": 0, "nombre_leads_meta": 0, "montant_leboncoin": 0}
    lignes = []
    for com in commerciaux_rows:
        row = db.execute(
            "SELECT * FROM refacturations WHERE commercial_id = ? AND mois = ?", (com["id"], mois)
        ).fetchone()
        ligne = refacturation_ligne(row if row is not None else vide, tarifs)
        ligne["commercial_id"] = com["id"]
        ligne["commercial_nom"] = com["nom"]
        lignes.append(ligne)

    return jsonify(mois=mois, tarifs=tarifs, lignes=lignes)


@app.get("/api/refacturation/historique")
@login_required
def historique_refacturation():
    """Total refacturé par mois et par commercial (pour le tableau de bord : les
    commissions dues d'un mois passé se calculent net de la refacturation de ce mois)."""
    db = get_db()
    tarifs = get_tarifs_refacturation(db)
    if peut_tout_voir(g.user):
        rows = db.execute("SELECT * FROM refacturations").fetchall()
    else:
        rows = db.execute("SELECT * FROM refacturations WHERE commercial_id = ?", (g.user["commercial_id"],)).fetchall()
    resultat = {}
    for r in rows:
        resultat.setdefault(r["mois"], {})[str(r["commercial_id"])] = refacturation_ligne(r, tarifs)["total"]
    return jsonify(resultat)


@app.put("/api/refacturation/nombre")
@ecriture_requise
def update_refacturation_nombre():
    data = request.get_json(silent=True) or {}
    categorie = data.get("categorie")
    if categorie not in ("call_center", "leads_meta"):
        return jsonify(error="Catégorie invalide"), 400

    if est_type_admin(g.user):
        commercial_id = data.get("commercial_id")
        if not commercial_id:
            return jsonify(error="commercial_id requis"), 400
    else:
        commercial_id = g.user["commercial_id"]

    try:
        nombre = int(data.get("nombre") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Nombre invalide"), 400
    if nombre < 0:
        return jsonify(error="Nombre invalide"), 400

    db = get_db()
    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
        return jsonify(error="Commercial inconnu"), 400

    mois = datetime.utcnow().strftime("%Y-%m")
    colonne = "nombre_call_center" if categorie == "call_center" else "nombre_leads_meta"
    db.execute(
        f"""INSERT INTO refacturations (commercial_id, mois, {colonne}) VALUES (?, ?, ?)
            ON CONFLICT(commercial_id, mois) DO UPDATE SET {colonne} = excluded.{colonne}""",
        (commercial_id, mois, nombre),
    )
    db.commit()
    return jsonify(ok=True)


@app.put("/api/refacturation/leboncoin")
@admin_required
def update_refacturation_leboncoin():
    data = request.get_json(silent=True) or {}
    commercial_id = data.get("commercial_id")
    if not commercial_id:
        return jsonify(error="commercial_id requis"), 400
    try:
        montant = float(data.get("montant") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Montant invalide"), 400

    db = get_db()
    if not db.execute("SELECT 1 FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone():
        return jsonify(error="Commercial inconnu"), 400

    mois = datetime.utcnow().strftime("%Y-%m")
    db.execute(
        """INSERT INTO refacturations (commercial_id, mois, montant_leboncoin) VALUES (?, ?, ?)
           ON CONFLICT(commercial_id, mois) DO UPDATE SET montant_leboncoin = excluded.montant_leboncoin""",
        (commercial_id, mois, montant),
    )
    db.commit()
    return jsonify(ok=True)


@app.put("/api/refacturation/tarifs")
@admin_required
def update_refacturation_tarif():
    data = request.get_json(silent=True) or {}
    categorie = data.get("categorie")
    if categorie not in ("call_center", "leads_meta"):
        return jsonify(error="Catégorie invalide"), 400
    try:
        prix = float(data.get("prix_unitaire") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Prix invalide"), 400

    db = get_db()
    db.execute(
        "INSERT INTO tarifs_refacturation (categorie, prix_unitaire) VALUES (?, ?) "
        "ON CONFLICT(categorie) DO UPDATE SET prix_unitaire = excluded.prix_unitaire",
        (categorie, prix),
    )
    db.commit()
    return jsonify(ok=True)


# ---------- Routes: charges fixes (admin uniquement) ----------
#
# Liste de postes de charges (nom + montant), propre à chaque entreprise et rattachée à un
# mois. Une charge « chaque mois » (recurrente) est recopiée automatiquement sur le mois
# suivant ; la modifier vaut pour ce mois et les suivants, la supprimer ou la décocher arrête
# le report. Une charge n'est créée, modifiée ou supprimée que dans le mois courant : les mois
# passés restent consultables (comme le CA) mais figés, pour garder un historique fiable.


def mois_courant_str():
    return datetime.utcnow().strftime("%Y-%m")


# Les charges sont saisies TTC ; seul le montant HT (après retrait de la TVA) entre
# dans le calcul du bénéfice. Une charge « sans TVA » (emprunt, assurance…) compte en entier.
TVA_CHARGES_FIXES = 0.20


def charge_fixe_dict(row, ent):
    return {
        "id": row["id"],
        "entreprise_id": row["entreprise_id"],
        "entreprise_nom": ent["nom"] if ent else None,
        "entreprise_couleur": ent["couleur"] if ent else None,
        "mois": row["mois"],
        "nom": row["nom"],
        "montant": row["montant"],
        "montant_ht": row["montant"] if row["sans_tva"] else row["montant"] / (1 + TVA_CHARGES_FIXES),
        "recurrente": bool(row["recurrente"]),
        "sans_tva": bool(row["sans_tva"]),
    }


def mois_suivant(mois):
    annee, m = int(mois[:4]), int(mois[5:7])
    return f"{annee + m // 12:04d}-{m % 12 + 1:02d}"


def reporter_charges_fixes(db):
    """Recopie les charges « chaque mois » jusqu'au mois courant, mois après mois (même si personne n'a ouvert
    l'appli pendant un mois entier). Sans effet si c'est déjà fait ; sûr avec plusieurs processus."""
    courant = mois_courant_str()
    dernier = db.execute("SELECT MAX(mois) AS m FROM charges_fixes_reports").fetchone()["m"]
    if dernier is None:  # premier passage : on part du dernier mois saisi avant le mois en cours
        dernier = db.execute("SELECT MAX(mois) AS m FROM charges_fixes WHERE mois < ?", (courant,)).fetchone()["m"]
    if dernier is None or dernier >= courant:
        return
    while dernier < courant:
        mois = mois_suivant(dernier)
        nouveau = db.execute(
            "INSERT OR IGNORE INTO charges_fixes_reports (mois, genere_le) VALUES (?, ?)",
            (mois, datetime.utcnow().isoformat(timespec="seconds")),
        ).rowcount
        if nouveau:
            db.execute(
                """INSERT INTO charges_fixes (entreprise_id, mois, nom, montant, recurrente, sans_tva)
                   SELECT entreprise_id, ?, nom, montant, 1, sans_tva FROM charges_fixes AS s
                   WHERE s.mois = ? AND s.recurrente = 1 AND NOT EXISTS (
                       SELECT 1 FROM charges_fixes AS d WHERE d.mois = ? AND d.entreprise_id = s.entreprise_id AND d.nom = s.nom)
                   ORDER BY s.id""",
                (mois, dernier, mois),
            )
        dernier = mois
    db.commit()


def enrichir_charge_fixe(db, row):
    ent = db.execute("SELECT * FROM entreprises WHERE id = ?", (row["entreprise_id"],)).fetchone()
    return charge_fixe_dict(row, ent)


# ---------- Routes: suivi des mandats ----------
#
# Chaque mandat appartient à un commercial. Un commercial voit, crée, modifie et supprime
# uniquement les siens ; l'admin et l'admin secondaire gèrent ceux de tous les commerciaux de
# toutes les entreprises ; l'animateur consulte tout en lecture seule.

SELECT_MANDATS = (
    "SELECT m.*, c.nom AS commercial_nom FROM mandats m "
    "LEFT JOIN commerciaux c ON c.id = m.commercial_id"
)


def mandat_dict(row):
    return {
        "id": row["id"],
        "entreprise_id": row["entreprise_id"],
        "commercial_id": row["commercial_id"],
        "commercial_nom": row["commercial_nom"],
        "marque": row["marque"],
        "modele": row["modele"],
        "prix_net_vendeur": row["prix_net_vendeur"],
        "prix_affiche": row["prix_affiche"],
        "date_dernier_appel": row["date_dernier_appel"],
        "lien_etude": row["lien_etude"],
        "commentaire_sharif": row["commentaire_sharif"],
        "commentaire_orkhan": row["commentaire_orkhan"],
        "date_entree_stock": row["date_entree_stock"],
        "maj_le": row["maj_le"],
        "maj_par": row["maj_par"],
    }


def lire_mandat(db, mandat_id):
    return db.execute(SELECT_MANDATS + " WHERE m.id = ?", (mandat_id,)).fetchone()


def parser_lien_etude(brut):
    """Lien (URL) vers l'étude du véhicule. Facultatif. Tolère ce qu'on obtient en copiant-collant
    depuis un téléphone ou une messagerie : caractères invisibles, guillemets, <…>, texte autour
    (« Lien : https://… » -> on garde la première adresse), « www.… » ou « site.fr/page » sans
    http (complétés en https://).
    Seuls les liens http(s) sont acceptés : le lien est cliquable dans l'application, un schéma
    comme javascript: ne doit jamais pouvoir être enregistré."""
    texte = "".join(c for c in (brut or "") if unicodedata.category(c) != "Cf").replace("\u00a0", " ").strip()
    if not texte:
        return "", None
    erreur = "Le lien de l'étude doit être une adresse web valide (http ou https)"

    trouve = re.search(r"(?:https?://|www\.)[^\s<>\"“”«»'‘’]+", texte, re.IGNORECASE)
    if trouve:
        lien = trouve.group(0).rstrip(".,;:!?")
    elif re.search(r"\s", texte):
        return None, erreur
    else:
        lien = texte.strip("<>\"'“”‘’«»")

    if not re.match(r"^[a-z][a-z0-9+.-]*://", lien, re.IGNORECASE):
        if re.match(r"^(javascript|data|vbscript|mailto|file|blob|tel|about|ftp)\s*:", lien, re.IGNORECASE):
            return None, erreur
        lien = "https://" + lien
    if len(lien) > 2000 or not re.match(r"^https?://[^\s/$.?#][^\s]*$", lien, re.IGNORECASE):
        return None, erreur
    return lien, None


def parser_prix(brut):
    """Prix positif ou nul, virgule acceptée. Retourne None si invalide."""
    try:
        valeur = float(str(brut if brut not in (None, "") else 0).replace(",", "."))
    except ValueError:
        return None
    return valeur if math.isfinite(valeur) else None


def parser_mandat(data, db):
    """Retourne (champs, erreur). Tous les champs sont relus à chaque enregistrement. Un
    commercial est toujours propriétaire de ses mandats ; l'admin choisit le commercial
    (l'entreprise en découle)."""
    marque = (data.get("marque") or "").strip()
    if not marque:
        return None, "La marque est requise"
    if g.user["role"] == "commercial":
        commercial_id = g.user["commercial_id"]
    else:
        commercial_id = data.get("commercial_id")
    try:
        commercial_id = int(commercial_id)
    except (TypeError, ValueError):
        commercial_id = None
    com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone() if commercial_id else None
    if com is None or com["supprime"]:
        return None, "Commercial requis"

    prix = parser_prix(data.get("prix_affiche"))
    prix_net = parser_prix(data.get("prix_net_vendeur"))
    if prix is None or prix_net is None:
        return None, "Prix invalide"
    if prix < 0 or prix_net < 0:
        return None, "Le prix ne peut pas être négatif"

    date_appel = (data.get("date_dernier_appel") or "").strip()
    if date_appel:
        try:
            datetime.strptime(date_appel, "%Y-%m-%d")
        except ValueError:
            return None, "Date du dernier appel invalide (format AAAA-MM-JJ)"
    date_entree = (data.get("date_entree_stock") or "").strip() or str(date.today())
    try:
        datetime.strptime(date_entree, "%Y-%m-%d")
    except ValueError:
        return None, "Date d'entrée en stock invalide (format AAAA-MM-JJ)"

    lien, erreur_lien = parser_lien_etude(data.get("lien_etude"))
    if erreur_lien:
        return None, erreur_lien

    return {
        "entreprise_id": com["entreprise_id"],
        "commercial_id": com["id"],
        "marque": marque,
        "modele": (data.get("modele") or "").strip(),
        "prix_net_vendeur": prix_net,
        "prix_affiche": prix,
        "date_dernier_appel": date_appel,
        "lien_etude": lien,
        "commentaire_sharif": (data.get("commentaire_sharif") or "").strip(),
        "commentaire_orkhan": (data.get("commentaire_orkhan") or "").strip(),
        "date_entree_stock": date_entree,
    }, None


def auteur_maj():
    """Nom affiché dans « Dernière mise à jour » : le nom de la fiche pour un commercial,
    sinon le nom du compte (ou son identifiant)."""
    if g.user["role"] == "commercial":
        com = get_db().execute("SELECT nom FROM commerciaux WHERE id = ?", (g.user["commercial_id"],)).fetchone()
        if com:
            return com["nom"]
    return g.user["nom"] or g.user["identifiant"] or ""


def maintenant_utc():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


try:
    from zoneinfo import ZoneInfo

    FUSEAU_PARIS = ZoneInfo("Europe/Paris")
except Exception:  # tzdata absent : on retombe sur la date du serveur
    FUSEAU_PARIS = None


def date_du_jour_paris():
    """Date du jour en France : le serveur tourne en UTC, ce qui donnerait la veille entre
    minuit et 1 h (2 h l'été) pour un commercial."""
    return datetime.now(FUSEAU_PARIS).date() if FUSEAU_PARIS else date.today()


def mandat_modifiable(row):
    """Admin / admin secondaire : tous les mandats. Commercial : uniquement les siens."""
    if est_type_admin(g.user):
        return True
    return g.user["role"] == "commercial" and row["commercial_id"] == g.user["commercial_id"]


@app.get("/api/mandats")
@login_required
def list_mandats():
    db = get_db()
    if g.user["role"] == "commercial":
        rows = db.execute(
            SELECT_MANDATS + " WHERE m.commercial_id = ? ORDER BY m.date_entree_stock, m.id", (g.user["commercial_id"],)
        ).fetchall()
    else:
        rows = db.execute(SELECT_MANDATS + " ORDER BY m.date_entree_stock, m.id").fetchall()
    return jsonify([mandat_dict(r) for r in rows])


@app.post("/api/mandats")
@ecriture_requise
def create_mandat():
    db = get_db()
    champs, erreur = parser_mandat(request.get_json(silent=True) or {}, db)
    if erreur:
        return jsonify(error=erreur), 400
    cur = db.execute(
        """INSERT INTO mandats (entreprise_id, commercial_id, marque, modele, prix_net_vendeur, prix_affiche,
           date_dernier_appel, lien_etude, commentaire_sharif, commentaire_orkhan, date_entree_stock, maj_le, maj_par)
           VALUES (:entreprise_id, :commercial_id, :marque, :modele, :prix_net_vendeur, :prix_affiche,
           :date_dernier_appel, :lien_etude, :commentaire_sharif, :commentaire_orkhan, :date_entree_stock,
           :maj_le, :maj_par)""",
        {**champs, "maj_le": maintenant_utc(), "maj_par": auteur_maj()},
    )
    db.commit()
    return jsonify(mandat_dict(lire_mandat(db, cur.lastrowid))), 201


@app.put("/api/mandats/<int:mandat_id>")
@ecriture_requise
def update_mandat(mandat_id):
    db = get_db()
    existant = db.execute("SELECT * FROM mandats WHERE id = ?", (mandat_id,)).fetchone()
    if existant is None or not mandat_modifiable(existant):
        return jsonify(error="Mandat introuvable"), 404
    champs, erreur = parser_mandat(request.get_json(silent=True) or {}, db)
    if erreur:
        return jsonify(error=erreur), 400
    db.execute(
        """UPDATE mandats SET entreprise_id = :entreprise_id, commercial_id = :commercial_id, marque = :marque,
           modele = :modele, prix_net_vendeur = :prix_net_vendeur, prix_affiche = :prix_affiche,
           date_dernier_appel = :date_dernier_appel, lien_etude = :lien_etude,
           commentaire_sharif = :commentaire_sharif, commentaire_orkhan = :commentaire_orkhan,
           date_entree_stock = :date_entree_stock, maj_le = :maj_le, maj_par = :maj_par WHERE id = :id""",
        {**champs, "id": mandat_id, "maj_le": maintenant_utc(), "maj_par": auteur_maj()},
    )
    # Mandat réattribué : les commentaires non lus de l'ancien commercial n'ont plus d'objet.
    if existant["commercial_id"] != champs["commercial_id"]:
        supprimer_notifications_mandat(db, mandat_id)
    # Commentaire effacé : la trace non lue qui le citait n'a plus lieu d'être.
    if not champs["commentaire_sharif"]:
        db.execute("DELETE FROM notifications WHERE mandat_id = ? AND type = 'commentaire' AND lu_le IS NULL", (mandat_id,))
    notification = None
    if commentaire_a_notifier(existant, champs):
        notification = enregistrer_notification_commentaire(db, mandat_id, champs)
    db.commit()
    if notification:
        envoyer_push_commentaire_apres_enregistrement(notification)
    return jsonify(mandat_dict(lire_mandat(db, mandat_id)))


@app.delete("/api/mandats/<int:mandat_id>")
@ecriture_requise
def delete_mandat(mandat_id):
    db = get_db()
    existant = db.execute("SELECT * FROM mandats WHERE id = ?", (mandat_id,)).fetchone()
    if existant is None or not mandat_modifiable(existant):
        return jsonify(error="Mandat introuvable"), 404
    db.execute("DELETE FROM mandats WHERE id = ?", (mandat_id,))
    supprimer_notifications_mandat(db, mandat_id)
    db.commit()
    return jsonify(ok=True)


@app.post("/api/mandats/<int:mandat_id>/relance")
@ecriture_requise
def mandat_relance(mandat_id):
    """« Relance faite » : la date du dernier appel passe à aujourd'hui. Le mandat sort des
    notifications « à rappeler » et y revient automatiquement 7 jours plus tard."""
    db = get_db()
    existant = db.execute("SELECT * FROM mandats WHERE id = ?", (mandat_id,)).fetchone()
    if existant is None or not mandat_modifiable(existant):
        return jsonify(error="Mandat introuvable"), 404
    db.execute(
        "UPDATE mandats SET date_dernier_appel = ?, maj_le = ?, maj_par = ? WHERE id = ?",
        (str(date_du_jour_paris()), maintenant_utc(), auteur_maj(), mandat_id),
    )
    db.commit()
    return jsonify(mandat_dict(lire_mandat(db, mandat_id)))


@app.post("/api/mandats/<int:mandat_id>/vendu")
@ecriture_requise
def mandat_vendu(mandat_id):
    """Un mandat est vendu : le commercial complète le dossier de vente (client, plaque, montants…).
    Le dossier est créé et le mandat retiré du suivi dans la MÊME transaction : jamais de mandat
    perdu sans dossier, ni de dossier créé en double. Si le dossier est refusé, le mandat reste."""
    db = get_db()
    mandat = db.execute("SELECT * FROM mandats WHERE id = ?", (mandat_id,)).fetchone()
    if mandat is None or not mandat_modifiable(mandat):
        return jsonify(error="Mandat introuvable"), 404
    data = request.get_json(silent=True) or {}
    if est_type_admin(g.user):
        data.setdefault("commercial_id", mandat["commercial_id"])
    dossier_id, erreur = inserer_dossier(db, data)
    if erreur:
        return erreur
    db.execute("DELETE FROM mandats WHERE id = ?", (mandat_id,))
    supprimer_notifications_mandat(db, mandat_id)
    db.commit()
    row = db.execute("SELECT * FROM dossiers WHERE id = ?", (dossier_id,)).fetchone()
    return jsonify(enrich(db, [row])[0]), 201


@app.get("/api/charges-fixes")
@admin_required
def list_charges_fixes():
    db = get_db()
    reporter_charges_fixes(db)
    rows = db.execute("SELECT * FROM charges_fixes ORDER BY mois DESC, id").fetchall()
    return jsonify([enrichir_charge_fixe(db, r) for r in rows])


@app.post("/api/charges-fixes")
@admin_required
def create_charge_fixe():
    data = request.get_json(silent=True) or {}
    nom = (data.get("nom") or "").strip()
    entreprise_id = data.get("entreprise_id")
    try:
        montant = float(data.get("montant") or 0)
    except (TypeError, ValueError):
        return jsonify(error="Montant invalide"), 400
    if not nom or montant <= 0:
        return jsonify(error="Nom et montant (>0) sont requis"), 400
    if not entreprise_id:
        return jsonify(error="Entreprise requise"), 400

    db = get_db()
    if not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
        return jsonify(error="Entreprise inconnue"), 400

    reporter_charges_fixes(db)
    cur = db.execute(
        "INSERT INTO charges_fixes (entreprise_id, mois, nom, montant, recurrente, sans_tva) VALUES (?, ?, ?, ?, ?, ?)",
        (entreprise_id, mois_courant_str(), nom, montant, 1 if data.get("recurrente", True) else 0, 1 if data.get("sans_tva") else 0),
    )
    db.commit()
    row = db.execute("SELECT * FROM charges_fixes WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(enrichir_charge_fixe(db, row)), 201


@app.put("/api/charges-fixes/<int:charge_id>")
@admin_required
def update_charge_fixe(charge_id):
    db = get_db()
    row = db.execute("SELECT * FROM charges_fixes WHERE id = ?", (charge_id,)).fetchone()
    if row is None:
        return jsonify(error="Charge introuvable"), 404
    if row["mois"] != mois_courant_str():
        return jsonify(error="Seules les charges du mois en cours peuvent être modifiées"), 400

    data = request.get_json(silent=True) or {}
    nom = (data.get("nom", row["nom"]) or "").strip()
    try:
        montant = float(data.get("montant", row["montant"]) or 0)
    except (TypeError, ValueError):
        return jsonify(error="Montant invalide"), 400
    if not nom or montant <= 0:
        return jsonify(error="Nom et montant (>0) sont requis"), 400

    recurrente = 1 if data.get("recurrente", row["recurrente"]) else 0
    sans_tva = 1 if data.get("sans_tva", row["sans_tva"]) else 0
    db.execute(
        "UPDATE charges_fixes SET nom = ?, montant = ?, recurrente = ?, sans_tva = ? WHERE id = ?",
        (nom, montant, recurrente, sans_tva, charge_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM charges_fixes WHERE id = ?", (charge_id,)).fetchone()
    return jsonify(enrichir_charge_fixe(db, row))


@app.delete("/api/charges-fixes/<int:charge_id>")
@admin_required
def delete_charge_fixe(charge_id):
    db = get_db()
    row = db.execute("SELECT * FROM charges_fixes WHERE id = ?", (charge_id,)).fetchone()
    if row is None:
        return jsonify(error="Charge introuvable"), 404
    if row["mois"] != mois_courant_str():
        return jsonify(error="Seules les charges du mois en cours peuvent être supprimées"), 400
    db.execute("DELETE FROM charges_fixes WHERE id = ?", (charge_id,))
    db.commit()
    return jsonify(ok=True)


# ---------- Routes: export Excel ----------
#
# Le fichier généré reproduit la structure du tableau de suivi papier/Excel
# existant (une feuille par commercial, colonnes VOITURE/PLAQUE/NOM/FRAIS
# INTER/MOYEN DE PAIEMENT/DATE/MONTANT CASHSENTINEL aux mêmes positions),
# afin qu'un copier-coller depuis ce fichier s'aligne directement dans le
# tableau réel. "MOYEN DE PAIEMENT" n'est pas suivi par l'app : la colonne
# reste vide, à compléter à la main. C'est un NOUVEAU fichier à chaque fois
# (l'app ne touche jamais le fichier de suivi réel de l'utilisateur).

EXPORT_ENTETES = {
    1: "VOITURE",
    3: "PLAQUE",
    4: "NOM",
    5: "FRAIS INTER",
    6: "MOYEN DE PAIEMENT",
    7: "DATE",
    8: "MONTANT CASHSENTINEL",
}


def nom_feuille_unique(nom_souhaite, noms_deja_pris):
    interdits = set('[]:*?/\\')
    base = "".join(c for c in nom_souhaite if c not in interdits).strip()[:31] or "Commercial"
    nom = base
    n = 2
    while nom in noms_deja_pris:
        suffixe = f" ({n})"
        nom = base[: 31 - len(suffixe)] + suffixe
        n += 1
    noms_deja_pris.add(nom)
    return nom


def construire_classeur_export(commerciaux_rows, dossiers_par_commercial):
    wb = Workbook()
    wb.remove(wb.active)
    noms_deja_pris = set()
    for com in commerciaux_rows:
        dossiers = dossiers_par_commercial.get(com["id"]) or []
        if not dossiers:
            continue
        ws = wb.create_sheet(nom_feuille_unique(com["nom"], noms_deja_pris))
        for col, entete in EXPORT_ENTETES.items():
            ws.cell(row=1, column=col, value=entete)
        for i, d in enumerate(dossiers, start=2):
            ws.cell(row=i, column=1, value=d["voiture"])
            ws.cell(row=i, column=3, value=d["plaque"])
            ws.cell(row=i, column=4, value=d["client"])
            ws.cell(row=i, column=5, value=d["frais_intermediation"])
            if d["moyen_paiement"]:
                ws.cell(row=i, column=6, value=d["moyen_paiement"])
            try:
                ws.cell(row=i, column=7, value=datetime.strptime(d["date"], "%Y-%m-%d").date())
            except ValueError:
                ws.cell(row=i, column=7, value=d["date"])
            ws.cell(row=i, column=8, value=d["mandat_total"] - d["frais_intermediation"])
        for col in (1, 3, 4, 6, 7, 8):
            ws.column_dimensions[get_column_letter(col)].width = 16
    return wb


def commerciaux_pour_export(db, entreprise_id):
    if entreprise_id and entreprise_id != "toutes":
        return db.execute(
            "SELECT * FROM commerciaux WHERE entreprise_id = ? ORDER BY nom", (entreprise_id,)
        ).fetchall()
    return db.execute("SELECT * FROM commerciaux ORDER BY nom").fetchall()


def generer_export(seulement_nouveaux):
    db = get_db()
    entreprise_id = request.args.get("entreprise_id")
    commerciaux_rows = commerciaux_pour_export(db, entreprise_id)

    dossiers_par_commercial = {}
    tous_ids = []
    for com in commerciaux_rows:
        if seulement_nouveaux:
            rows = db.execute(
                "SELECT * FROM dossiers WHERE commercial_id = ? AND exporte_excel_le IS NULL ORDER BY date DESC, id DESC",
                (com["id"],),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM dossiers WHERE commercial_id = ? ORDER BY date DESC, id DESC", (com["id"],)
            ).fetchall()
        if rows:
            dossiers_par_commercial[com["id"]] = rows
            tous_ids.extend(r["id"] for r in rows)

    if not tous_ids:
        message = "Aucun nouveau dossier depuis le dernier export" if seulement_nouveaux else "Aucun dossier à exporter"
        return jsonify(error=message), 400

    wb = construire_classeur_export(commerciaux_rows, dossiers_par_commercial)

    maintenant = datetime.utcnow().isoformat()
    db.executemany("UPDATE dossiers SET exporte_excel_le = ? WHERE id = ?", [(maintenant, i) for i in tous_ids])
    db.commit()

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    prefixe = "mise-a-jour" if seulement_nouveaux else "export"
    nom_fichier = f"{prefixe}-hse-motors-{date.today().isoformat()}.xlsx"
    return Response(
        buffer.read(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nom_fichier}"'},
    )


@app.post("/api/export-excel")
@admin_required
def export_excel_complet():
    return generer_export(seulement_nouveaux=False)


@app.post("/api/export-excel/maj")
@admin_required
def export_excel_maj():
    return generer_export(seulement_nouveaux=True)


# ---------- États des lieux de réception ----------
#
# Cycle de vie : un brouillon (données + photos sur le volume) est validé par un PDF. À la
# validation, le PDF est écrit et les photos et signatures sont supprimées immédiatement. Le PDF
# est la seule trace : l'agent le télécharge ou le partage depuis son téléphone, et il est
# effacé du serveur 7 jours plus tard. Un brouillon abandonné disparaît aussi après 7 jours.

EDL_DIR = DATA_DIR / "etats_des_lieux"
EDL_CONSERVATION_JOURS = 7
EDL_PDF_NOM = "etat-des-lieux.pdf"
EDL_MAX_FICHIERS = 60


def _maintenant_iso():
    return datetime.utcnow().isoformat(timespec="seconds")


def _numero_edl(edl_id):
    return f"EDL-{edl_id:05d}"


def _dossier_edl(edl_id):
    return EDL_DIR / str(edl_id)


def _chemin_fichier_edl(edl_id, cle):
    extension = "png" if etat_des_lieux.est_signature(cle) else "jpg"
    return _dossier_edl(edl_id) / f"{cle}.{extension}"


def _fichiers_edl(edl_id):
    """Clés des photos et signatures actuellement stockées pour cet état des lieux."""
    dossier = _dossier_edl(edl_id)
    if not dossier.is_dir():
        return set()
    return {f.stem for f in dossier.iterdir() if f.suffix in (".jpg", ".png")}


def _supprimer_fichiers_edl(edl_id, garder_pdf=False):
    dossier = _dossier_edl(edl_id)
    if not dossier.is_dir():
        return
    for f in dossier.iterdir():
        if garder_pdf and f.name == EDL_PDF_NOM:
            continue
        f.unlink(missing_ok=True)
    if not garder_pdf:
        shutil.rmtree(dossier, ignore_errors=True)


def purger_etats_des_lieux(db):
    """Supprime les brouillons abandonnés et les PDF arrivés à échéance (7 jours)."""
    limite_brouillon = (datetime.utcnow() - timedelta(days=EDL_CONSERVATION_JOURS)).isoformat(timespec="seconds")
    perimes = db.execute(
        "SELECT id FROM etats_des_lieux WHERE (statut = 'brouillon' AND modifie_le < ?) "
        "OR (statut = 'termine' AND pdf_expire_le < ?)",
        (limite_brouillon, _maintenant_iso()),
    ).fetchall()
    for r in perimes:
        _supprimer_fichiers_edl(r["id"])
        db.execute("DELETE FROM etats_des_lieux WHERE id = ?", (r["id"],))
    if perimes:
        db.commit()


def _edl_lisible(row, user):
    if user["role"] in ("admin", "admin_secondaire", "animateur"):
        return True
    return row["utilisateur_id"] == user["id"]


def _edl_modifiable(row, user):
    if user["role"] == "animateur":
        return False
    return _edl_lisible(row, user)


def _charger_edl(edl_id, ecriture=False):
    """Renvoie (ligne, None) ou (None, réponse d'erreur)."""
    db = get_db()
    row = db.execute("SELECT * FROM etats_des_lieux WHERE id = ?", (edl_id,)).fetchone()
    if row is None:
        return None, (jsonify(error="État des lieux introuvable (peut-être supprimé après 7 jours)"), 404)
    autorise = _edl_modifiable(row, g.user) if ecriture else _edl_lisible(row, g.user)
    if not autorise:
        return None, (jsonify(error="Accès refusé"), 403)
    return row, None


def _edl_resume(row, db, entreprises_par_id):
    donnees = json.loads(row["donnees"] or "{}")
    vehicule = donnees.get("vehicule", {})
    vendeur = donnees.get("vendeur", {})
    entreprise = entreprises_par_id.get(row["entreprise_id"])
    pdf = _dossier_edl(row["id"]) / EDL_PDF_NOM
    return {
        "id": row["id"],
        "numero": _numero_edl(row["id"]),
        "statut": row["statut"],
        "entreprise_id": row["entreprise_id"],
        "entreprise_nom": entreprise["nom"] if entreprise else "",
        "entreprise_couleur": entreprise["couleur"] if entreprise else "#8B93A1",
        "agent_nom": row["agent_nom"],
        "plaque": vehicule.get("plaque", ""),
        "vehicule": vehicule.get("marque_modele", ""),
        "vendeur": f"{vendeur.get('prenom', '')} {vendeur.get('nom', '')}".strip(),
        "cree_le": row["cree_le"],
        "modifie_le": row["modifie_le"],
        "termine_le": row["termine_le"],
        "pdf_expire_le": row["pdf_expire_le"],
        "pdf_disponible": row["statut"] == "termine" and pdf.exists(),
    }


def _edl_detail(row, db):
    entreprises = {e["id"]: e for e in db.execute("SELECT * FROM entreprises").fetchall()}
    resume = _edl_resume(row, db, entreprises)
    resume["donnees"] = etat_des_lieux.nettoyer_donnees(json.loads(row["donnees"] or "{}"))
    resume["fichiers"] = sorted(_fichiers_edl(row["id"]))
    return resume


@app.get("/api/etats-des-lieux/modele")
@login_required
def modele_etat_des_lieux():
    return jsonify(etat_des_lieux.modele())


@app.get("/api/etats-des-lieux")
@login_required
def lister_etats_des_lieux():
    db = get_db()
    purger_etats_des_lieux(db)
    if g.user["role"] in ("admin", "admin_secondaire", "animateur"):
        rows = db.execute("SELECT * FROM etats_des_lieux ORDER BY modifie_le DESC").fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM etats_des_lieux WHERE utilisateur_id = ? ORDER BY modifie_le DESC", (g.user["id"],)
        ).fetchall()
    entreprises = {e["id"]: e for e in db.execute("SELECT * FROM entreprises").fetchall()}
    return jsonify([_edl_resume(r, db, entreprises) for r in rows])


@app.post("/api/etats-des-lieux")
@ecriture_requise
def creer_etat_des_lieux():
    db = get_db()
    data = request.get_json(silent=True) or {}
    user = g.user
    if user["role"] == "commercial":
        com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (user["commercial_id"],)).fetchone()
        entreprise_id, agent_nom = com["entreprise_id"], com["nom"]
    else:
        try:
            entreprise_id = int(data.get("entreprise_id"))
        except (TypeError, ValueError):
            return jsonify(error="Choisissez l'entreprise concernée"), 400
        if not db.execute("SELECT 1 FROM entreprises WHERE id = ?", (entreprise_id,)).fetchone():
            return jsonify(error="Entreprise introuvable"), 404
        agent_nom = user["nom"] or user["identifiant"]
    maintenant = _maintenant_iso()
    cur = db.execute(
        "INSERT INTO etats_des_lieux (entreprise_id, utilisateur_id, agent_nom, donnees, cree_le, modifie_le) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (entreprise_id, user["id"], agent_nom, json.dumps(etat_des_lieux.donnees_vides(), ensure_ascii=False),
         maintenant, maintenant),
    )
    db.commit()
    row = db.execute("SELECT * FROM etats_des_lieux WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(_edl_detail(row, db)), 201


@app.get("/api/etats-des-lieux/<int:edl_id>")
@login_required
def lire_etat_des_lieux(edl_id):
    row, erreur = _charger_edl(edl_id)
    if erreur:
        return erreur
    return jsonify(_edl_detail(row, get_db()))


@app.put("/api/etats-des-lieux/<int:edl_id>")
@ecriture_requise
def enregistrer_etat_des_lieux(edl_id):
    """Sauvegarde automatique du brouillon (appelée à chaque modification du formulaire)."""
    row, erreur = _charger_edl(edl_id, ecriture=True)
    if erreur:
        return erreur
    if row["statut"] != "brouillon":
        return jsonify(error="Cet état des lieux est déjà validé"), 409
    data = request.get_json(silent=True) or {}
    donnees = etat_des_lieux.nettoyer_donnees(data.get("donnees"))
    db = get_db()
    db.execute(
        "UPDATE etats_des_lieux SET donnees = ?, modifie_le = ? WHERE id = ?",
        (json.dumps(donnees, ensure_ascii=False), _maintenant_iso(), edl_id),
    )
    db.commit()
    # Un dégât retiré du formulaire emporte sa photo.
    gardes = {f"degat_{d['id']}" for d in donnees["degats"]}
    for cle in _fichiers_edl(edl_id):
        if cle.startswith("degat_") and cle not in gardes:
            _chemin_fichier_edl(edl_id, cle).unlink(missing_ok=True)
    return jsonify(ok=True)


@app.put("/api/etats-des-lieux/<int:edl_id>/fichiers/<cle>")
@ecriture_requise
def deposer_fichier_etat_des_lieux(edl_id, cle):
    row, erreur = _charger_edl(edl_id, ecriture=True)
    if erreur:
        return erreur
    if row["statut"] != "brouillon":
        return jsonify(error="Cet état des lieux est déjà validé"), 409
    if not etat_des_lieux.cle_fichier_valide(cle):
        return jsonify(error="Emplacement de photo inconnu"), 400
    if cle not in _fichiers_edl(edl_id) and len(_fichiers_edl(edl_id)) >= EDL_MAX_FICHIERS:
        return jsonify(error="Trop de photos pour cet état des lieux"), 400
    octets = request.get_data()
    if not octets:
        return jsonify(error="Fichier vide"), 400
    try:
        if etat_des_lieux.est_signature(cle):
            traite = etat_des_lieux.traiter_signature(octets)
        else:
            traite = etat_des_lieux.traiter_photo(octets)
    except ValueError as e:
        return jsonify(error=str(e)), 400

    chemin = _chemin_fichier_edl(edl_id, cle)
    chemin.parent.mkdir(parents=True, exist_ok=True)
    temporaire = chemin.with_name(f".{chemin.name}.{secrets.token_hex(4)}.tmp")
    temporaire.write_bytes(traite)
    temporaire.replace(chemin)
    db = get_db()
    db.execute("UPDATE etats_des_lieux SET modifie_le = ? WHERE id = ?", (_maintenant_iso(), edl_id))
    db.commit()
    return jsonify(ok=True, cle=cle, taille=len(traite))


@app.get("/api/etats-des-lieux/<int:edl_id>/fichiers/<cle>")
@login_required
def lire_fichier_etat_des_lieux(edl_id, cle):
    row, erreur = _charger_edl(edl_id)
    if erreur:
        return erreur
    if not etat_des_lieux.cle_fichier_valide(cle):
        return jsonify(error="Emplacement de photo inconnu"), 400
    chemin = _chemin_fichier_edl(edl_id, cle)
    if not chemin.exists():
        return jsonify(error="Photo absente"), 404
    type_mime = "image/png" if etat_des_lieux.est_signature(cle) else "image/jpeg"
    reponse = Response(chemin.read_bytes(), mimetype=type_mime)
    reponse.headers["Cache-Control"] = "private, no-store"
    return reponse


@app.delete("/api/etats-des-lieux/<int:edl_id>/fichiers/<cle>")
@ecriture_requise
def supprimer_fichier_etat_des_lieux(edl_id, cle):
    row, erreur = _charger_edl(edl_id, ecriture=True)
    if erreur:
        return erreur
    if row["statut"] != "brouillon":
        return jsonify(error="Cet état des lieux est déjà validé"), 409
    if not etat_des_lieux.cle_fichier_valide(cle):
        return jsonify(error="Emplacement de photo inconnu"), 400
    _chemin_fichier_edl(edl_id, cle).unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/etats-des-lieux/<int:edl_id>/terminer")
@ecriture_requise
def terminer_etat_des_lieux(edl_id):
    row, erreur = _charger_edl(edl_id, ecriture=True)
    if erreur:
        return erreur
    if row["statut"] != "brouillon":
        return jsonify(error="Cet état des lieux est déjà validé"), 409
    db = get_db()

    donnees = etat_des_lieux.nettoyer_donnees(json.loads(row["donnees"] or "{}"))
    presents = _fichiers_edl(edl_id)
    manquants = etat_des_lieux.elements_manquants(donnees, presents)
    if manquants:
        return jsonify(error="L'état des lieux n'est pas complet", manquants=manquants), 400

    entreprise = db.execute("SELECT * FROM entreprises WHERE id = ?", (row["entreprise_id"],)).fetchone()
    fichiers = {cle: _chemin_fichier_edl(edl_id, cle).read_bytes() for cle in presents}
    maintenant = _maintenant_iso()
    meta = {
        "numero": _numero_edl(edl_id),
        "entreprise_nom": entreprise["nom"],
        "entreprise_adresse": entreprise["adresse"] or "",
        "agent_nom": row["agent_nom"],
        "cree_le": row["cree_le"],
        "termine_le": maintenant,
    }
    try:
        pdf = etat_des_lieux.generer_pdf(meta, donnees, fichiers)
    except Exception as e:
        app.logger.exception("Échec de génération du PDF d'état des lieux %s", edl_id)
        return jsonify(error=f"Impossible de générer le PDF : {e}"), 500

    chemin_pdf = _dossier_edl(edl_id) / EDL_PDF_NOM
    chemin_pdf.write_bytes(pdf)
    # Le PDF contient tout : les photos et signatures sont supprimées tout de suite.
    _supprimer_fichiers_edl(edl_id, garder_pdf=True)
    expire = (datetime.utcnow() + timedelta(days=EDL_CONSERVATION_JOURS)).isoformat(timespec="seconds")
    db.execute(
        "UPDATE etats_des_lieux SET statut = 'termine', termine_le = ?, modifie_le = ?, pdf_expire_le = ? WHERE id = ?",
        (maintenant, maintenant, expire, edl_id),
    )
    db.commit()

    row = db.execute("SELECT * FROM etats_des_lieux WHERE id = ?", (edl_id,)).fetchone()
    return jsonify(_edl_detail(row, db))


@app.get("/api/etats-des-lieux/<int:edl_id>/pdf")
@login_required
def telecharger_pdf_etat_des_lieux(edl_id):
    row, erreur = _charger_edl(edl_id)
    if erreur:
        return erreur
    chemin = _dossier_edl(edl_id) / EDL_PDF_NOM
    if row["statut"] != "termine" or not chemin.exists():
        return jsonify(error="PDF indisponible"), 404
    plaque = json.loads(row["donnees"] or "{}").get("vehicule", {}).get("plaque", "")
    nom = re.sub(r"[^A-Za-z0-9_-]", "", plaque) or _numero_edl(edl_id)
    reponse = Response(chemin.read_bytes(), mimetype="application/pdf")
    mode = "attachment" if request.args.get("telecharger") else "inline"
    reponse.headers["Content-Disposition"] = f'{mode}; filename="etat-des-lieux-{nom}.pdf"'
    reponse.headers["Cache-Control"] = "private, no-store"
    return reponse


@app.delete("/api/etats-des-lieux/<int:edl_id>")
@ecriture_requise
def supprimer_etat_des_lieux(edl_id):
    row, erreur = _charger_edl(edl_id, ecriture=True)
    if erreur:
        return erreur
    _supprimer_fichiers_edl(edl_id)
    db = get_db()
    db.execute("DELETE FROM etats_des_lieux WHERE id = ?", (edl_id,))
    db.commit()
    return jsonify(ok=True)


# ---------- Routes: recherche client ----------
#
# Fiche d'un client qui cherche un véhicule (ce qu'il veut, son budget, comment le joindre). Même
# règle de droits que les mandats : un commercial voit, crée, modifie et supprime uniquement les
# siennes ; l'admin et l'admin secondaire gèrent celles de tous ; l'animateur consulte en lecture seule.
# Seuls le nom, le prénom et le téléphone sont obligatoires.

CARBURANTS_RECHERCHE = ("Essence", "Diesel", "Hybride", "Hybride rechargeable", "Électrique", "GPL", "Autre")
BOITES_RECHERCHE = ("Manuelle", "Automatique")
SELECT_RECHERCHES = (
    "SELECT r.*, c.nom AS commercial_nom FROM recherches_clients r "
    "LEFT JOIN commerciaux c ON c.id = r.commercial_id"
)


def recherche_dict(row):
    return {
        "id": row["id"],
        "entreprise_id": row["entreprise_id"],
        "commercial_id": row["commercial_id"],
        "commercial_nom": row["commercial_nom"],
        "nom": row["nom"],
        "prenom": row["prenom"],
        "telephone": row["telephone"],
        "marque": row["marque"],
        "modele": row["modele"],
        "carburant": row["carburant"],
        "boite": row["boite"],
        "annee": row["annee"],
        "motorisation": row["motorisation"],
        "prix": row["prix"],
        "couleur": row["couleur"],
        "cree_le": row["cree_le"],
        "maj_le": row["maj_le"],
        "maj_par": row["maj_par"],
    }


def lire_recherche(db, recherche_id):
    return db.execute(SELECT_RECHERCHES + " WHERE r.id = ?", (recherche_id,)).fetchone()


def parser_telephone(brut):
    """Retourne (téléphone, erreur). Accepte les saisies habituelles (06 12 34 56 78, +33 6 12…,
    06.12.34.56.78) ; il faut entre 8 et 15 chiffres. Le résultat ne contient que des caractères sûrs :
    il sert de lien « appeler » cliquable dans l'appli."""
    texte = " ".join(str(brut or "").split())
    if not texte:
        return None, "Le numéro de téléphone est requis"
    if len(texte) > 25 or not re.fullmatch(r"\+?[0-9 .\-/()]+", texte):
        return None, "Numéro de téléphone invalide"
    if not 8 <= sum(c.isdigit() for c in texte) <= 15:
        return None, "Numéro de téléphone invalide (8 à 15 chiffres)"
    return texte, None


def texte_libre(valeur, longueur=80):
    return " ".join(str(valeur or "").split())[:longueur]


def parser_recherche(data, db):
    """Retourne (champs, erreur). Un commercial est toujours propriétaire de ses fiches ; l'admin
    choisit le commercial (l'entreprise en découle)."""
    nom, prenom = texte_libre(data.get("nom")), texte_libre(data.get("prenom"))
    if not nom:
        return None, "Le nom est requis"
    if not prenom:
        return None, "Le prénom est requis"
    telephone, erreur_tel = parser_telephone(data.get("telephone"))
    if erreur_tel:
        return None, erreur_tel

    if g.user["role"] == "commercial":
        commercial_id = g.user["commercial_id"]
    else:
        commercial_id = data.get("commercial_id")
    try:
        commercial_id = int(commercial_id)
    except (TypeError, ValueError):
        commercial_id = None
    com = db.execute("SELECT * FROM commerciaux WHERE id = ?", (commercial_id,)).fetchone() if commercial_id else None
    if com is None or com["supprime"]:
        return None, "Commercial requis"

    carburant = (data.get("carburant") or "").strip()
    if carburant and carburant not in CARBURANTS_RECHERCHE:
        return None, "Carburant invalide"
    boite = (data.get("boite") or "").strip()
    if boite and boite not in BOITES_RECHERCHE:
        return None, "Boîte de vitesses invalide"

    annee = data.get("annee")
    if annee not in (None, ""):
        try:
            annee = int(str(annee).strip())
        except ValueError:
            return None, "Année invalide"
        if not 1950 <= annee <= date.today().year + 1:
            return None, f"L'année doit être comprise entre 1950 et {date.today().year + 1}"
    else:
        annee = None

    prix = data.get("prix")
    if prix not in (None, ""):
        prix = parser_prix(prix)
        if prix is None:
            return None, "Prix invalide"
        if prix < 0:
            return None, "Le prix ne peut pas être négatif"
    else:
        prix = None

    return {
        "entreprise_id": com["entreprise_id"],
        "commercial_id": com["id"],
        "nom": nom,
        "prenom": prenom,
        "telephone": telephone,
        "marque": texte_libre(data.get("marque")),
        "modele": texte_libre(data.get("modele")),
        "carburant": carburant,
        "boite": boite,
        "annee": annee,
        "motorisation": texte_libre(data.get("motorisation")),
        "prix": prix,
        "couleur": texte_libre(data.get("couleur"), 40),
    }, None


@app.get("/api/recherches-clients")
@login_required
def list_recherches():
    db = get_db()
    if g.user["role"] == "commercial":
        rows = db.execute(
            SELECT_RECHERCHES + " WHERE r.commercial_id = ? ORDER BY r.cree_le DESC, r.id DESC", (g.user["commercial_id"],)
        ).fetchall()
    else:
        rows = db.execute(SELECT_RECHERCHES + " ORDER BY r.cree_le DESC, r.id DESC").fetchall()
    return jsonify([recherche_dict(r) for r in rows])


@app.post("/api/recherches-clients")
@ecriture_requise
def create_recherche():
    db = get_db()
    champs, erreur = parser_recherche(request.get_json(silent=True) or {}, db)
    if erreur:
        return jsonify(error=erreur), 400
    maintenant = maintenant_utc()
    cur = db.execute(
        """INSERT INTO recherches_clients (entreprise_id, commercial_id, nom, prenom, telephone, marque, modele, carburant,
           boite, annee, motorisation, prix, couleur, cree_le, maj_le, maj_par)
           VALUES (:entreprise_id, :commercial_id, :nom, :prenom, :telephone, :marque, :modele, :carburant,
           :boite, :annee, :motorisation, :prix, :couleur, :maintenant, :maintenant, :maj_par)""",
        {**champs, "maintenant": maintenant, "maj_par": auteur_maj()},
    )
    db.commit()
    return jsonify(recherche_dict(lire_recherche(db, cur.lastrowid))), 201


@app.put("/api/recherches-clients/<int:recherche_id>")
@ecriture_requise
def update_recherche(recherche_id):
    db = get_db()
    existante = db.execute("SELECT * FROM recherches_clients WHERE id = ?", (recherche_id,)).fetchone()
    if existante is None or not mandat_modifiable(existante):
        return jsonify(error="Recherche introuvable"), 404
    champs, erreur = parser_recherche(request.get_json(silent=True) or {}, db)
    if erreur:
        return jsonify(error=erreur), 400
    db.execute(
        """UPDATE recherches_clients SET entreprise_id = :entreprise_id, commercial_id = :commercial_id, nom = :nom,
           prenom = :prenom, telephone = :telephone, marque = :marque, modele = :modele, carburant = :carburant,
           boite = :boite, annee = :annee, motorisation = :motorisation, prix = :prix, couleur = :couleur,
           maj_le = :maj_le, maj_par = :maj_par WHERE id = :id""",
        {**champs, "id": recherche_id, "maj_le": maintenant_utc(), "maj_par": auteur_maj()},
    )
    db.commit()
    return jsonify(recherche_dict(lire_recherche(db, recherche_id)))


@app.delete("/api/recherches-clients/<int:recherche_id>")
@ecriture_requise
def delete_recherche(recherche_id):
    db = get_db()
    existante = db.execute("SELECT * FROM recherches_clients WHERE id = ?", (recherche_id,)).fetchone()
    if existante is None or not mandat_modifiable(existante):
        return jsonify(error="Recherche introuvable"), 404
    db.execute("DELETE FROM recherches_clients WHERE id = ?", (recherche_id,))
    db.commit()
    return jsonify(ok=True)


# ---------- Notifications push (rappels sur téléphone) ----------
#
# Chaque appareil qui active les rappels s'inscrit auprès du service de notification d'Apple ou
# de Google. Chaque matin (du lundi au samedi à 8 h 30, heure de Paris), le serveur envoie à chaque
# personne inscrite le nombre de mandats à rappeler ; le service worker affiche la notification et
# met le chiffre sur l'icône de l'appli. Sur iPhone, chaque envoi doit afficher une notification
# visible (pas d'envoi « silencieux ») : on n'envoie donc que lorsqu'il y a quelque chose à dire.

try:
    from pywebpush import WebPushException, webpush
except ImportError:  # bibliothèque absente : l'appli fonctionne, sans les rappels push
    webpush = None
    WebPushException = Exception

PUSH_SUJET = os.environ.get("PUSH_SUJET") or "https://hse-motors.up.railway.app"
PUSH_HEURE_ENVOI = (8, 30)
PUSH_FIN_FENETRE_HEURE = 12  # un redémarrage tardif ne déclenche pas d'envoi après midi
PUSH_MAX_APPAREILS_PAR_UTILISATEUR = 10
# Seuls les vrais services de notification sont acceptés comme destination : sans cette liste, un
# utilisateur connecté pourrait faire envoyer des requêtes du serveur vers une adresse quelconque.
PUSH_HOTES_AUTORISES = (
    ".push.apple.com", ".googleapis.com", ".push.services.mozilla.com", ".notify.windows.com",
)

_vapid_cache = {}


def charger_vapid():
    """Identité du serveur auprès d'Apple/Google (clés VAPID). Créées au premier besoin et gardées sur
    le volume : elles survivent aux déploiements. La création est atomique (plusieurs workers)."""
    if "vapid" in _vapid_cache:
        return _vapid_cache["vapid"]
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid

    chemin = DATA_DIR / "vapid_private.pem"
    if not chemin.exists():
        try:
            fd = os.open(chemin, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            fd = None
        if fd is not None:
            nouveau = Vapid()
            nouveau.generate_keys()
            os.write(fd, nouveau.private_pem())
            os.close(fd)
    for _ in range(50):  # un autre worker peut être en train d'écrire le fichier
        if chemin.exists() and chemin.stat().st_size > 0:
            break
        time.sleep(0.1)
    vapid = Vapid.from_file(str(chemin))
    brut = vapid.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    _vapid_cache["vapid"] = vapid
    _vapid_cache["cle_publique"] = base64.urlsafe_b64encode(brut).rstrip(b"=").decode()
    return vapid


def cle_publique_vapid():
    charger_vapid()
    return _vapid_cache["cle_publique"]


def endpoint_autorise(endpoint):
    if not isinstance(endpoint, str) or len(endpoint) > 1000:
        return False
    try:
        analyse = urlparse(endpoint)
    except ValueError:
        return False
    hote = (analyse.hostname or "").lower()
    return analyse.scheme == "https" and any(hote.endswith(s) or hote == s.lstrip(".") for s in PUSH_HOTES_AUTORISES)


def mandats_a_rappeler_pour(db, user, aujourd_hui):
    """Mêmes règles que la pastille de l'appli : plus de 7 jours depuis le dernier appel (ou depuis
    l'entrée en stock). Un commercial voit les siens ; admin, admin secondaire et animateur, tous.
    Un compte sans accès au suivi mandat n'en reçoit aucun (ni pastille, ni rappel du matin)."""
    if not a_acces_mandats(user):
        return []
    if user["role"] == "commercial":
        lignes = db.execute("SELECT * FROM mandats WHERE commercial_id = ?", (user["commercial_id"],)).fetchall()
    else:
        lignes = db.execute("SELECT * FROM mandats").fetchall()
    retards = []
    for m in lignes:
        try:
            reference = date.fromisoformat(m["date_dernier_appel"] or m["date_entree_stock"])
        except (TypeError, ValueError):
            continue
        jours = (aujourd_hui - reference).days
        if jours > 7:
            retards.append({"nom": f"{m['marque']} {m['modele']}".strip(), "jours": jours})
    retards.sort(key=lambda r: -r["jours"])
    return retards


def commentaires_non_lus_pour(db, user):
    """Notifications non lues à afficher à cet utilisateur : un commercial reçoit les siennes ; un compte admin
    reçoit les retours des commerciaux sur ses « Dossier incomplet » (indépendamment de l'accès au suivi mandat)."""
    if est_type_admin(user):
        return db.execute(
            """SELECT id, 0 AS mandat_id, dossier_id, type, auteur, vehicule, texte, cree_le FROM retours_suivi
               WHERE destinataire_id = ? AND lu_le IS NULL ORDER BY cree_le DESC, id DESC""",
            (user["id"],),
        ).fetchall()
    if user["role"] != "commercial" or not a_acces_mandats(user):
        return []
    return db.execute(
        "SELECT * FROM notifications WHERE commercial_id = ? AND lu_le IS NULL ORDER BY cree_le DESC, id DESC",
        (user["commercial_id"],),
    ).fetchall()


def compter_a_traiter(db, user, aujourd_hui):
    """Nombre affiché sur l'icône de l'appli : mandats à rappeler + commentaires non lus."""
    return len(mandats_a_rappeler_pour(db, user, aujourd_hui)) + len(commentaires_non_lus_pour(db, user)) + nb_messages_non_lus(db, user["id"])


def pluriel(n, singulier, pluriel_):
    return f"{n} {singulier if n == 1 else pluriel_}"


def payload_rappels(db, user, aujourd_hui, prefixe=""):
    retards = mandats_a_rappeler_pour(db, user, aujourd_hui)
    commentaires = commentaires_non_lus_pour(db, user)
    n, c = len(retards), len(commentaires)
    if n + c == 0:
        return None  # le résumé du matin ne part pas pour de simples messages non lus (ils ont déjà eu leur notification)
    parties = []
    if n:
        parties.append(pluriel(n, "mandat à rappeler", "mandats à rappeler"))
    if c:
        parties.append(pluriel(c, "notification non lue", "notifications non lues"))
    noms = [r["nom"] for r in retards[:3]] if n else [x["vehicule"] for x in commentaires[:3]]
    total = n if n else c
    corps = ", ".join(noms) + (f" et {total - 3} autre{'s' if total - 3 > 1 else ''}" if total > 3 else "")
    return {
        "titre": prefixe + " · ".join(parties),
        "corps": corps,
        "nombre": n + c + nb_messages_non_lus(db, user["id"]),
        "url": "/?vue=notifications",
    }


# ---------- Commentaire déposé sur un mandat : notification + trace ----------
#
# Quand « Commentaires Steven » est écrit ou modifié sur un mandat par quelqu'un d'autre que le
# commercial concerné, celui-ci reçoit une notification sur son téléphone (avec le début du texte) et une
# trace non lue dans la rubrique Notifications, jusqu'à ce qu'il la marque comme lue.

NOM_COMMENTAIRE_ADMIN = os.environ.get("NOM_COMMENTAIRE_ADMIN") or "Steven"
EXTRAIT_COMMENTAIRE_MAX = 120


def extrait(texte, longueur=EXTRAIT_COMMENTAIRE_MAX):
    texte = " ".join(str(texte or "").split())
    return texte if len(texte) <= longueur else texte[: longueur - 1].rstrip() + "…"


def commentaire_a_notifier(existant, champs):
    """Vrai si le commentaire de l'admin vient d'être écrit ou modifié (non vide, différent de
    l'ancien) par quelqu'un d'autre que le commercial propriétaire du mandat."""
    nouveau = champs["commentaire_sharif"]
    ancien = (existant["commentaire_sharif"] or "").strip()
    auteur_est_le_commercial = g.user["role"] == "commercial" and g.user["commercial_id"] == champs["commercial_id"]
    return bool(nouveau) and nouveau != ancien and not auteur_est_le_commercial


def supprimer_notifications_mandat(db, mandat_id):
    db.execute("DELETE FROM notifications WHERE mandat_id = ?", (mandat_id,))


def enregistrer_notification_commentaire(db, mandat_id, champs):
    """Crée (ou met à jour) la trace non lue du mandat : jamais deux lignes non lues pour le même mandat."""
    vehicule = f"{champs['marque']} {champs['modele']}".strip()
    texte = champs["commentaire_sharif"][:2000]
    maintenant = maintenant_utc()
    existante = db.execute(
        "SELECT id FROM notifications WHERE mandat_id = ? AND type = 'commentaire' AND lu_le IS NULL", (mandat_id,)
    ).fetchone()
    if existante:
        db.execute(
            "UPDATE notifications SET commercial_id = ?, auteur = ?, vehicule = ?, texte = ?, cree_le = ? WHERE id = ?",
            (champs["commercial_id"], NOM_COMMENTAIRE_ADMIN, vehicule, texte, maintenant, existante["id"]),
        )
    else:
        db.execute(
            """INSERT INTO notifications (commercial_id, mandat_id, type, auteur, vehicule, texte, cree_le)
               VALUES (?, ?, 'commentaire', ?, ?, ?, ?)""",
            (champs["commercial_id"], mandat_id, NOM_COMMENTAIRE_ADMIN, vehicule, texte, maintenant),
        )
    return {"commercial_id": champs["commercial_id"], "mandat_id": mandat_id, "auteur": NOM_COMMENTAIRE_ADMIN, "vehicule": vehicule, "texte": texte}


def envoyer_push_commentaire(notification):
    """Envoie la notification aux appareils du commercial. Ouvre sa propre connexion : prévu pour tourner
    en arrière-plan, sans jamais ralentir ni faire échouer l'enregistrement du mandat."""
    if webpush is None:
        return 0
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        envoyes = 0
        aujourd_hui = date_du_jour_paris()
        for user in db.execute("SELECT * FROM utilisateurs WHERE role = 'commercial' AND commercial_id = ?", (notification["commercial_id"],)).fetchall():
            payload = {
                "titre": f"Commentaire de {notification['auteur']}",
                "corps": f"{notification['vehicule']} : « {extrait(notification['texte'])} »",
                "nombre": compter_a_traiter(db, user, aujourd_hui),
                "url": "/?vue=notifications",
                "tag": f"commentaire-mandat-{notification['mandat_id']}",  # une mise à jour remplace l'ancienne
            }
            envoyes += envoyer_a_utilisateur(db, user["id"], payload)
        return envoyes
    except Exception:
        app.logger.exception("Échec de l'envoi de la notification de commentaire")
        return 0
    finally:
        db.close()


def envoyer_push_commentaire_apres_enregistrement(notification):
    if app.config.get("PUSH_SYNCHRONE"):  # tests
        envoyer_push_commentaire(notification)
    else:
        threading.Thread(target=envoyer_push_commentaire, args=(notification,), daemon=True).start()


# ---------- Messagerie interne ----------
#
# Chaque compte (admin, admin secondaire, commercial, animateur) peut écrire à n'importe quel autre. Les
# conversations sont privées : un compte ne lit que les messages qu'il a envoyés ou reçus, administrateur
# compris. Le destinataire reçoit une notification push ; la pastille « non lus » disparaît quand il ouvre la
# conversation. L'écran se met à jour par interrogation régulière (pas de connexion permanente).

MESSAGE_MAX = 2000
MESSAGES_MAX_PAR_CHARGEMENT = 200
NOM_AFFICHE_SQL = "COALESCE(c.nom, NULLIF(TRIM(u.nom), ''), CASE WHEN u.role = 'admin' THEN 'Administrateur' ELSE u.identifiant END)"
SELECT_CONTACTS = f"""SELECT u.id, u.role, {NOM_AFFICHE_SQL} AS nom, e.nom AS entreprise
    FROM utilisateurs u
    LEFT JOIN commerciaux c ON c.id = u.commercial_id
    LEFT JOIN entreprises e ON e.id = c.entreprise_id"""
LIBELLES_ROLE = {"admin": "Administrateur", "admin_secondaire": "Administration", "commercial": "Commercial", "animateur": "Animateur"}


def nb_messages_non_lus(db, utilisateur_id):
    return db.execute("SELECT COUNT(*) FROM messages WHERE destinataire_id = ? AND lu_le IS NULL", (utilisateur_id,)).fetchone()[0]


def contact_messagerie(db, utilisateur_id):
    """Un compte actif de la messagerie (None s'il n'existe pas, ou si c'est un commercial désactivé)."""
    return db.execute(
        SELECT_CONTACTS + " WHERE u.id = ? AND (u.commercial_id IS NULL OR c.actif = 1)", (utilisateur_id,)
    ).fetchone()


def message_dict(row, moi):
    return {"id": row["id"], "de_moi": row["expediteur_id"] == moi, "texte": row["texte"], "cree_le": row["cree_le"], "lu": row["lu_le"] is not None}


@app.after_request
def messagerie_jamais_en_cache(reponse):
    """Les messages ne doivent jamais être gardés en cache (navigateur, proxy) : ni stockés ni rejoués."""
    if request.path.startswith("/api/messagerie"):
        reponse.headers["Cache-Control"] = "no-store, private"
        reponse.headers["Pragma"] = "no-cache"
    return reponse


@app.get("/api/messagerie/non-lus")
@login_required
def messagerie_non_lus():
    return jsonify(total=nb_messages_non_lus(get_db(), g.user["id"]))


@app.get("/api/messagerie/contacts")
@login_required
def messagerie_contacts():
    """Tous les autres comptes, avec le dernier message échangé et le nombre de messages non lus."""
    db = get_db()
    moi = g.user["id"]
    contacts = db.execute(
        SELECT_CONTACTS + " WHERE u.id != ? AND (u.commercial_id IS NULL OR c.actif = 1)", (moi,)
    ).fetchall()
    non_lus = {r["expediteur_id"]: r["n"] for r in db.execute(
        "SELECT expediteur_id, COUNT(*) AS n FROM messages WHERE destinataire_id = ? AND lu_le IS NULL GROUP BY expediteur_id", (moi,))}
    derniers = {}
    for r in db.execute(
        """SELECT m.* FROM messages m WHERE m.id IN (
               SELECT MAX(id) FROM messages WHERE expediteur_id = ? OR destinataire_id = ?
               GROUP BY CASE WHEN expediteur_id = ? THEN destinataire_id ELSE expediteur_id END)""", (moi, moi, moi)):
        derniers[r["destinataire_id"] if r["expediteur_id"] == moi else r["expediteur_id"]] = r
    resultat = []
    for c in contacts:
        dernier = derniers.get(c["id"])
        resultat.append({
            "id": c["id"],
            "nom": c["nom"],
            "role": LIBELLES_ROLE.get(c["role"], c["role"]),
            "entreprise": c["entreprise"],
            "non_lus": non_lus.get(c["id"], 0),
            "dernier": message_dict(dernier, moi) if dernier else None,
        })
    # Conversations récentes d'abord, puis les autres par ordre alphabétique.
    resultat.sort(key=lambda r: (r["dernier"] is None, -(r["dernier"]["id"] if r["dernier"] else 0), r["nom"].lower()))
    return jsonify(resultat)


@app.get("/api/messagerie/<int:autre_id>")
@login_required
def messagerie_conversation(autre_id):
    """Messages échangés avec un compte : les plus récents au premier chargement, ou seulement ceux qui suivent
    `apres`. Avec `lire=1`, les messages reçus sont marqués comme lus (la conversation est ouverte à l'écran)."""
    db = get_db()
    moi = g.user["id"]
    if autre_id == moi or contact_messagerie(db, autre_id) is None:
        return jsonify(error="Destinataire introuvable"), 404
    try:
        apres = max(0, int(request.args.get("apres", 0)))
    except ValueError:
        apres = 0
    if request.args.get("lire") == "1":
        db.execute(
            "UPDATE messages SET lu_le = ? WHERE destinataire_id = ? AND expediteur_id = ? AND lu_le IS NULL",
            (maintenant_utc(), moi, autre_id),
        )
        db.commit()
    entre_nous = "((expediteur_id = ? AND destinataire_id = ?) OR (expediteur_id = ? AND destinataire_id = ?))"
    params = (moi, autre_id, autre_id, moi)
    if apres:
        rows = db.execute(f"SELECT * FROM messages WHERE {entre_nous} AND id > ? ORDER BY id LIMIT ?", (*params, apres, MESSAGES_MAX_PAR_CHARGEMENT)).fetchall()
    else:
        rows = db.execute(
            f"SELECT * FROM (SELECT * FROM messages WHERE {entre_nous} ORDER BY id DESC LIMIT ?) ORDER BY id", (*params, MESSAGES_MAX_PAR_CHARGEMENT)
        ).fetchall()
    dernier_lu = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM messages WHERE expediteur_id = ? AND destinataire_id = ? AND lu_le IS NOT NULL", (moi, autre_id)
    ).fetchone()[0]
    return jsonify(messages=[message_dict(r, moi) for r in rows], dernier_lu_id=dernier_lu, non_lus_total=nb_messages_non_lus(db, moi))


@app.post("/api/messagerie/<int:autre_id>")
@login_required
def messagerie_envoyer(autre_id):
    db = get_db()
    moi = g.user["id"]
    destinataire = contact_messagerie(db, autre_id)
    if autre_id == moi or destinataire is None:
        return jsonify(error="Destinataire introuvable"), 404
    texte = (request.get_json(silent=True) or {}).get("texte")
    if not isinstance(texte, str) or not texte.strip():
        return jsonify(error="Le message est vide"), 400
    texte = texte.strip()
    if len(texte) > MESSAGE_MAX:
        return jsonify(error=f"Message trop long ({MESSAGE_MAX} caractères maximum)"), 400
    cur = db.execute(
        "INSERT INTO messages (expediteur_id, destinataire_id, texte, cree_le) VALUES (?, ?, ?, ?)", (moi, autre_id, texte, maintenant_utc())
    )
    db.commit()
    row = db.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    expediteur = contact_messagerie(db, moi)
    envoyer_push_message_apres_enregistrement(autre_id, moi, expediteur["nom"] if expediteur else "Message", texte)
    return jsonify(message_dict(row, moi)), 201


def envoyer_push_message(destinataire_id, expediteur_id, nom_expediteur, texte):
    """Push au destinataire. Connexion propre : prévu pour tourner en arrière-plan sans ralentir l'envoi."""
    if webpush is None:
        return 0
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        user = db.execute("SELECT * FROM utilisateurs WHERE id = ?", (destinataire_id,)).fetchone()
        if user is None:
            return 0
        payload = {
            "titre": nom_expediteur,
            "corps": extrait(texte, 140),
            "nombre": compter_a_traiter(db, user, date_du_jour_paris()),
            "url": f"/?vue=messagerie&avec={expediteur_id}",
            "tag": f"message-{expediteur_id}",  # les messages d'une même personne se remplacent à l'écran
        }
        return envoyer_a_utilisateur(db, destinataire_id, payload)
    except Exception:
        app.logger.exception("Échec de l'envoi de la notification de message")
        return 0
    finally:
        db.close()


def envoyer_push_message_apres_enregistrement(destinataire_id, expediteur_id, nom_expediteur, texte):
    if app.config.get("PUSH_SYNCHRONE"):  # tests
        envoyer_push_message(destinataire_id, expediteur_id, nom_expediteur, texte)
    else:
        threading.Thread(target=envoyer_push_message, args=(destinataire_id, expediteur_id, nom_expediteur, texte), daemon=True).start()


# ---------- État des documents d'un dossier : notification au commercial ----------
#
# Quand, dans le Suivi ventes, un admin déclare « Incomplet » les documents du vendeur et/ou de l'acheteur avec
# la liste de ce qui manque, le commercial du dossier reçoit « Dossier incomplet : il manque … ». Quand les
# documents vendeur ET acheteur sont tous deux « Complet », il reçoit « Dossier validé ». Chaque notification
# laisse une trace non lue dans la rubrique Notifications et part en push sur ses appareils.

TYPE_DOCS_INCOMPLETS = "documents_incomplets"
TYPE_DOSSIER_VALIDE = "dossier_valide"
TITRES_NOTIFICATION_DOSSIER = {TYPE_DOCS_INCOMPLETS: "Dossier incomplet", TYPE_DOSSIER_VALIDE: "Dossier validé"}
SUIVI_COTES_DOCUMENTS = (("vendeur", "drive_vendeur", "manquant_vendeur"), ("acheteur", "drive_acheteur", "manquant_acheteur"))


def manquants_signales(suivi):
    """{côté: [documents manquants]} pour chaque côté déclaré « Incomplet » avec au moins un manquant écrit."""
    resultat = {}
    if suivi is None:
        return resultat
    for cote, drive, manquant in SUIVI_COTES_DOCUMENTS:
        lignes = [ligne.strip() for ligne in (suivi[manquant] or "").splitlines() if ligne.strip()]
        if suivi[drive] == "Incomplet" and lignes:
            resultat[cote] = lignes
    return resultat


def dossier_valide(suivi):
    return suivi is not None and all(suivi[drive] == "Complet" for _, drive, _ in SUIVI_COTES_DOCUMENTS)


def libelle_dossier(dossier):
    return " · ".join(x for x in (dossier["voiture"], dossier["client"]) if x)


def texte_documents_incomplets(manquants):
    return "\n".join(f"Documents {cote} incomplets. Il manque : {', '.join(lignes)}" for cote, lignes in manquants.items())


def notifier_documents_dossier(db, dossier, avant, apres):
    """Crée la trace de notification si l'état des documents vient de changer dans le sens d'un signalement.
    Renvoie les informations à pousser sur le téléphone du commercial (après commit), ou None."""
    manquants_apres = manquants_signales(apres)
    manquants_avant = manquants_signales(avant)
    if manquants_apres and any(manquants_avant.get(cote) != lignes for cote, lignes in manquants_apres.items()):
        type_, texte = TYPE_DOCS_INCOMPLETS, texte_documents_incomplets(manquants_apres)
    elif dossier_valide(apres) and not dossier_valide(avant):
        type_, texte = TYPE_DOSSIER_VALIDE, "Documents vendeur et acheteur complets : le dossier est validé."
    else:
        return None
    # Une notification devenue fausse (ancien « incomplet » quand le dossier est validé, et inversement) disparaît.
    contraire = TYPE_DOSSIER_VALIDE if type_ == TYPE_DOCS_INCOMPLETS else TYPE_DOCS_INCOMPLETS
    db.execute("DELETE FROM notifications WHERE dossier_id = ? AND type = ? AND lu_le IS NULL", (dossier["id"], contraire))
    auteur = g.user["nom"] or g.user["identifiant"]
    vehicule = libelle_dossier(dossier)
    maintenant = maintenant_utc()
    existante = db.execute(
        "SELECT id FROM notifications WHERE dossier_id = ? AND type = ? AND lu_le IS NULL", (dossier["id"], type_)
    ).fetchone()
    if existante:
        db.execute(
            "UPDATE notifications SET commercial_id = ?, auteur_id = ?, auteur = ?, vehicule = ?, texte = ?, cree_le = ? WHERE id = ?",
            (dossier["commercial_id"], g.user["id"], auteur, vehicule, texte, maintenant, existante["id"]),
        )
    else:
        db.execute(
            """INSERT INTO notifications (commercial_id, mandat_id, dossier_id, type, auteur_id, auteur, vehicule, texte, cree_le)
               VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (dossier["commercial_id"], dossier["id"], type_, g.user["id"], auteur, vehicule, texte, maintenant),
        )
    return {"commercial_id": dossier["commercial_id"], "dossier_id": dossier["id"], "type": type_, "vehicule": vehicule, "texte": texte}


def envoyer_push_dossier(notification):
    """Push aux appareils du commercial. Connexion propre : prévu pour tourner en arrière-plan."""
    if webpush is None:
        return 0
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        envoyes = 0
        aujourd_hui = date_du_jour_paris()
        for user in db.execute("SELECT * FROM utilisateurs WHERE role = 'commercial' AND commercial_id = ?", (notification["commercial_id"],)).fetchall():
            payload = {
                "titre": TITRES_NOTIFICATION_DOSSIER[notification["type"]],
                "corps": f"{notification['vehicule']} : {extrait(notification['texte'], 160)}",
                "nombre": compter_a_traiter(db, user, aujourd_hui),
                "url": "/?vue=notifications&onglet=vente",
                "tag": f"dossier-{notification['dossier_id']}-{notification['type']}",  # une mise à jour remplace l'ancienne
            }
            envoyes += envoyer_a_utilisateur(db, user["id"], payload)
        return envoyes
    except Exception:
        app.logger.exception("Échec de l'envoi de la notification de dossier")
        return 0
    finally:
        db.close()


def envoyer_push_dossier_apres_enregistrement(notification):
    if app.config.get("PUSH_SYNCHRONE"):  # tests
        envoyer_push_dossier(notification)
    else:
        threading.Thread(target=envoyer_push_dossier, args=(notification,), daemon=True).start()


def notification_dict(row):
    return {
        "id": row["id"],
        "mandat_id": row["mandat_id"],
        "dossier_id": row["dossier_id"],
        "type": row["type"],
        "auteur": row["auteur"],
        "vehicule": row["vehicule"],
        "texte": row["texte"],
        "cree_le": row["cree_le"],
    }


@app.get("/api/notifications")
@login_required
def list_notifications():
    return jsonify([notification_dict(r) for r in commentaires_non_lus_pour(get_db(), g.user)])


@app.post("/api/notifications/<int:notification_id>/lu")
@ecriture_requise
def notification_lue(notification_id):
    db = get_db()
    if est_type_admin(g.user):
        cur = db.execute(
            "UPDATE retours_suivi SET lu_le = ? WHERE id = ? AND destinataire_id = ? AND lu_le IS NULL",
            (maintenant_utc(), notification_id, g.user["id"]),
        )
        if cur.rowcount == 0 and db.execute("SELECT 1 FROM retours_suivi WHERE id = ? AND destinataire_id = ?", (notification_id, g.user["id"])).fetchone() is None:
            return jsonify(error="Notification introuvable"), 404
        db.commit()
        return jsonify(ok=True)
    row = db.execute("SELECT * FROM notifications WHERE id = ?", (notification_id,)).fetchone()
    if row is None or g.user["role"] != "commercial" or row["commercial_id"] != g.user["commercial_id"]:
        return jsonify(error="Notification introuvable"), 404
    db.execute("UPDATE notifications SET lu_le = ? WHERE id = ? AND lu_le IS NULL", (maintenant_utc(), notification_id))
    db.commit()
    return jsonify(ok=True)


@app.post("/api/notifications/tout-lire")
@ecriture_requise
def notifications_toutes_lues():
    db = get_db()
    categorie = (request.get_json(silent=True) or {}).get("categorie")  # "mandat", "vente", ou tout
    if est_type_admin(g.user):  # les notifications d'un compte admin sont toutes de la catégorie « suivi vente »
        if categorie != "mandat":
            db.execute("UPDATE retours_suivi SET lu_le = ? WHERE destinataire_id = ? AND lu_le IS NULL", (maintenant_utc(), g.user["id"]))
            db.commit()
        return jsonify(ok=True)
    if g.user["role"] != "commercial":
        return jsonify(ok=True)
    # « Dossier incomplet » demande un choix (Traité ou Commentaire) : « Tout marquer comme lu » n'y touche pas.
    filtre = f" AND type != '{TYPE_DOCS_INCOMPLETS}'"
    if categorie == "vente":
        filtre = f" AND type = '{TYPE_DOSSIER_VALIDE}'"
    elif categorie == "mandat":
        filtre = f" AND type NOT IN ('{TYPE_DOCS_INCOMPLETS}', '{TYPE_DOSSIER_VALIDE}')"
    db.execute("UPDATE notifications SET lu_le = ? WHERE commercial_id = ? AND lu_le IS NULL" + filtre, (maintenant_utc(), g.user["commercial_id"]))
    db.commit()
    return jsonify(ok=True)


# ---------- Retour du commercial sur un « Dossier incomplet » : « Traité » ou commentaire ----------
#
# Sur une notification « Dossier incomplet », le commercial choisit « Traité » (la notification se ferme et le
# compte admin qui avait signalé le manque est prévenu) ou « Commentaire » (le texte est envoyé à ce compte admin et
# gardé dans la colonne « Commentaire » du Suivi ventes ; la notification reste ouverte tant qu'il n'a pas cliqué
# sur « Traité »). Si l'auteur du signalement n'est plus connu, tous les comptes admin sont prévenus.

TYPE_RETOUR_TRAITE = "retour_traite"
TYPE_RETOUR_COMMENTAIRE = "retour_commentaire"
TITRES_RETOUR = {TYPE_RETOUR_TRAITE: "Dossier traité", TYPE_RETOUR_COMMENTAIRE: "Nouveau commentaire"}


def notification_incomplete_du_commercial(db, notification_id):
    """La notification « Dossier incomplet » non lue de ce commercial, ou None."""
    if g.user["role"] != "commercial":
        return None
    return db.execute(
        "SELECT * FROM notifications WHERE id = ? AND commercial_id = ? AND type = ? AND lu_le IS NULL",
        (notification_id, g.user["commercial_id"], TYPE_DOCS_INCOMPLETS),
    ).fetchone()


def destinataires_du_retour(db, notification):
    if notification["auteur_id"]:
        row = db.execute(
            "SELECT id FROM utilisateurs WHERE id = ? AND role IN ('admin', 'admin_secondaire')", (notification["auteur_id"],)
        ).fetchone()
        if row:
            return [row["id"]]
    return [r["id"] for r in db.execute("SELECT id FROM utilisateurs WHERE role IN ('admin', 'admin_secondaire')").fetchall()]


def nom_du_commercial_connecte(db):
    com = db.execute("SELECT nom FROM commerciaux WHERE id = ?", (g.user["commercial_id"],)).fetchone()
    return (com["nom"] if com else None) or g.user["nom"] or g.user["identifiant"]


def creer_retours(db, notification, type_, texte):
    """Une ligne non lue par compte admin prévenu. Renvoie de quoi pousser les notifications (après commit)."""
    auteur = nom_du_commercial_connecte(db)
    maintenant = maintenant_utc()
    envois = []
    for destinataire_id in destinataires_du_retour(db, notification):
        cur = db.execute(
            """INSERT INTO retours_suivi (destinataire_id, dossier_id, type, auteur, vehicule, texte, cree_le)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (destinataire_id, notification["dossier_id"], type_, auteur, notification["vehicule"], texte, maintenant),
        )
        envois.append({"destinataire_id": destinataire_id, "retour_id": cur.lastrowid, "type": type_, "auteur": auteur, "vehicule": notification["vehicule"], "texte": texte})
    return envois


def envoyer_push_retours(envois):
    """Push aux appareils des comptes admin prévenus. Connexion propre : prévu pour tourner en arrière-plan."""
    if webpush is None or not envois:
        return 0
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        total = 0
        aujourd_hui = date_du_jour_paris()
        for e in envois:
            user = db.execute("SELECT * FROM utilisateurs WHERE id = ?", (e["destinataire_id"],)).fetchone()
            if user is None:
                continue
            if e["type"] == TYPE_RETOUR_TRAITE:
                titre, corps = TITRES_RETOUR[e["type"]], f"{e['vehicule']} : {e['auteur']} a traité les documents manquants."
            else:
                titre, corps = f"Commentaire de {e['auteur']}", f"{e['vehicule']} : {extrait(e['texte'], 160)}"
            total += envoyer_a_utilisateur(db, user["id"], {
                "titre": titre,
                "corps": corps,
                "nombre": compter_a_traiter(db, user, aujourd_hui),
                "url": "/?vue=notifications&onglet=vente",
                "tag": f"retour-{e['retour_id']}",
            })
        return total
    except Exception:
        app.logger.exception("Échec de l'envoi de la notification de retour sur un dossier")
        return 0
    finally:
        db.close()


def envoyer_push_retours_apres_enregistrement(envois):
    if app.config.get("PUSH_SYNCHRONE"):  # tests
        envoyer_push_retours(envois)
    else:
        threading.Thread(target=envoyer_push_retours, args=(envois,), daemon=True).start()


@app.post("/api/notifications/<int:notification_id>/traiter")
@ecriture_requise
def notification_traitee(notification_id):
    db = get_db()
    notification = notification_incomplete_du_commercial(db, notification_id)
    if notification is None:
        return jsonify(error="Notification introuvable ou déjà traitée"), 404
    db.execute("UPDATE notifications SET lu_le = ? WHERE id = ?", (maintenant_utc(), notification_id))
    envois = creer_retours(db, notification, TYPE_RETOUR_TRAITE, "")
    db.commit()
    envoyer_push_retours_apres_enregistrement(envois)
    return jsonify(ok=True)


@app.post("/api/notifications/<int:notification_id>/commenter")
@ecriture_requise
def notification_commentee(notification_id):
    db = get_db()
    notification = notification_incomplete_du_commercial(db, notification_id)
    if notification is None:
        return jsonify(error="Notification introuvable ou déjà traitée"), 404
    texte = str((request.get_json(silent=True) or {}).get("texte") or "").strip()
    if not texte:
        return jsonify(error="Écris ton commentaire avant d'envoyer"), 400
    if len(texte) > SUIVI_TEXTE_MAX:
        return jsonify(error=f"Le commentaire ne peut pas dépasser {SUIVI_TEXTE_MAX} caractères"), 400
    auteur = nom_du_commercial_connecte(db)
    db.execute(
        "INSERT INTO suivi_commentaires (dossier_id, auteur, texte, cree_le) VALUES (?, ?, ?, ?)",
        (notification["dossier_id"], auteur, texte, maintenant_utc()),
    )
    envois = creer_retours(db, notification, TYPE_RETOUR_COMMENTAIRE, texte)
    db.commit()
    envoyer_push_retours_apres_enregistrement(envois)
    return jsonify(ok=True), 201


def envoyer_notification(abonnement, payload):
    """Retourne « ok », « expire » (abonnement à supprimer : appareil désinstallé ou autorisation retirée)
    ou « erreur » (problème passager : on réessaiera au prochain envoi)."""
    try:
        webpush(
            subscription_info={"endpoint": abonnement["endpoint"], "keys": {"p256dh": abonnement["p256dh"], "auth": abonnement["auth"]}},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=charger_vapid(),
            vapid_claims={"sub": PUSH_SUJET},
            ttl=12 * 3600,
            timeout=10,
        )
        return "ok"
    except WebPushException as e:
        statut = getattr(getattr(e, "response", None), "status_code", None)
        if statut in (404, 410):
            return "expire"
        app.logger.warning("Échec d'envoi push (%s) : %s", statut, str(e)[:200])
        return "erreur"
    except Exception as e:  # réseau, clé, etc. : ne jamais faire tomber l'appelant
        app.logger.warning("Échec d'envoi push : %s", str(e)[:200])
        return "erreur"


def envoyer_a_utilisateur(db, utilisateur_id, payload):
    """Envoie à tous les appareils d'un utilisateur ; supprime ceux dont l'abonnement a expiré."""
    envoyes = 0
    for abo in db.execute("SELECT * FROM push_abonnements WHERE utilisateur_id = ?", (utilisateur_id,)).fetchall():
        resultat = envoyer_notification(abo, payload)
        if resultat == "ok":
            envoyes += 1
            db.execute("UPDATE push_abonnements SET dernier_succes = ? WHERE id = ?", (maintenant_utc(), abo["id"]))
        elif resultat == "expire":
            db.execute("DELETE FROM push_abonnements WHERE id = ?", (abo["id"],))
    db.commit()
    return envoyes


def envoyer_rappels_du_matin(db, maintenant):
    """Envoi quotidien. `maintenant` : date et heure de Paris. Le créneau du jour est réservé en base
    avant l'envoi : avec plusieurs workers (ou un redémarrage), un seul envoie, une seule fois par jour."""
    if webpush is None or maintenant.weekday() == 6:  # pas d'envoi le dimanche
        return 0
    minutes = maintenant.hour * 60 + maintenant.minute
    if not (PUSH_HEURE_ENVOI[0] * 60 + PUSH_HEURE_ENVOI[1] <= minutes < PUSH_FIN_FENETRE_HEURE * 60):
        return 0
    cle = f"matin:{maintenant.date()}"
    cur = db.execute("INSERT OR IGNORE INTO push_envois (cle, envoye_le) VALUES (?, ?)", (cle, maintenant_utc()))
    db.execute("DELETE FROM push_envois WHERE envoye_le < ?", ((datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),))
    db.commit()
    if cur.rowcount == 0:
        return 0
    envoyes = 0
    utilisateurs = db.execute(
        "SELECT * FROM utilisateurs WHERE id IN (SELECT DISTINCT utilisateur_id FROM push_abonnements)"
    ).fetchall()
    for user in utilisateurs:
        payload = payload_rappels(db, user, maintenant.date())
        if payload:
            envoyes += envoyer_a_utilisateur(db, user["id"], payload)
    return envoyes


def boucle_rappels_push():
    while True:
        time.sleep(60)
        db = None
        try:
            db = sqlite3.connect(DB_PATH, timeout=30)
            db.row_factory = sqlite3.Row
            envoyer_rappels_du_matin(db, datetime.now(FUSEAU_PARIS) if FUSEAU_PARIS else datetime.now())
        except Exception:
            app.logger.exception("Échec de la tâche d'envoi des rappels")
        finally:
            if db is not None:
                db.close()


def demarrer_rappels_push():
    if webpush is not None:
        threading.Thread(target=boucle_rappels_push, daemon=True).start()


@app.get("/api/push/config")
@login_required
def push_config():
    if webpush is None:
        return jsonify(disponible=False)
    return jsonify(disponible=True, cle_publique=cle_publique_vapid())


@app.post("/api/push/abonner")
@login_required
def push_abonner():
    data = request.get_json(silent=True) or {}
    cles = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    endpoint, p256dh, auth = data.get("endpoint"), cles.get("p256dh"), cles.get("auth")
    if not endpoint_autorise(endpoint):
        return jsonify(error="Service de notification non reconnu"), 400
    if not all(isinstance(x, str) and 0 < len(x) <= 300 for x in (p256dh, auth)):
        return jsonify(error="Clés d'abonnement invalides"), 400
    db = get_db()
    # Un même téléphone prêté à quelqu'un d'autre : l'abonnement passe au dernier utilisateur connecté.
    db.execute(
        """INSERT INTO push_abonnements (utilisateur_id, endpoint, p256dh, auth, cree_le) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(endpoint) DO UPDATE SET utilisateur_id = excluded.utilisateur_id, p256dh = excluded.p256dh,
           auth = excluded.auth, cree_le = excluded.cree_le""",
        (g.user["id"], endpoint, p256dh, auth, maintenant_utc()),
    )
    db.execute(
        """DELETE FROM push_abonnements WHERE utilisateur_id = ? AND id NOT IN
           (SELECT id FROM push_abonnements WHERE utilisateur_id = ? ORDER BY id DESC LIMIT ?)""",
        (g.user["id"], g.user["id"], PUSH_MAX_APPAREILS_PAR_UTILISATEUR),
    )
    db.commit()
    return jsonify(ok=True)


@app.post("/api/push/desabonner")
@login_required
def push_desabonner():
    endpoint = (request.get_json(silent=True) or {}).get("endpoint")
    db = get_db()
    db.execute("DELETE FROM push_abonnements WHERE endpoint = ? AND utilisateur_id = ?", (endpoint, g.user["id"]))
    db.commit()
    return jsonify(ok=True)


@app.post("/api/push/test")
@login_required
def push_test():
    """Notification d'essai vers les appareils de l'utilisateur connecté, avec ses vrais chiffres."""
    if webpush is None:
        return jsonify(error="Les rappels push ne sont pas disponibles sur ce serveur"), 503
    db = get_db()
    payload = payload_rappels(db, g.user, date_du_jour_paris(), prefixe="Test : ")
    if payload is None:
        payload = {"titre": "Rappels activés", "corps": "Aucun mandat à rappeler pour le moment.", "nombre": 0, "url": "/?vue=notifications"}
    envoyes = envoyer_a_utilisateur(db, g.user["id"], payload)
    if envoyes == 0:
        return jsonify(error="Aucun appareil n'a reçu la notification : réactivez les rappels sur ce téléphone"), 409
    return jsonify(ok=True, envoyes=envoyes)


# ---------- Sauvegardes et journal d'activité (administrateur principal) ----------

SAUVEGARDE_VERIFICATION_SECONDES = 3600


def boucle_sauvegardes():
    """Chaque worker se réveille toutes les heures ; le verrou de sauvegardes.py garantit qu'un seul
    fait réellement la sauvegarde quotidienne. Le journal est purgé au passage."""
    time.sleep(45)
    while True:
        try:
            sauvegardes.sauvegarde_automatique_si_necessaire(DB_PATH, DATA_DIR)
        except Exception:
            app.logger.exception("Sauvegarde automatique : échec")
        db = None
        try:
            db = sqlite3.connect(DB_PATH, timeout=30)
            journal.purger(db)
        except Exception:
            app.logger.exception("Purge du journal : échec")
        finally:
            if db is not None:
                db.close()
        time.sleep(SAUVEGARDE_VERIFICATION_SECONDES)


def demarrer_sauvegardes():
    if not app.config.get("TESTING_SANS_THREADS"):
        threading.Thread(target=boucle_sauvegardes, daemon=True).start()


@app.get("/api/sauvegardes")
@admin_complet_requis
def lister_sauvegardes():
    return jsonify(sauvegardes.etat(DATA_DIR))


@app.post("/api/sauvegardes")
@admin_complet_requis
def creer_sauvegarde_manuelle():
    try:
        info = sauvegardes.creer(DB_PATH, DATA_DIR, "manuel")
    except FileExistsError:
        return jsonify(error="Une sauvegarde vient d'être faite, réessayez dans une seconde"), 409
    except Exception:
        app.logger.exception("Sauvegarde manuelle : échec")
        return jsonify(error="La sauvegarde a échoué, rien n'a été enregistré"), 500
    journal.ecrire(get_db(), g.user, "a créé une sauvegarde de la base", "securite", {"type": "valeurs", "lignes": [["Fichier", info["nom"]]]})
    return jsonify(info), 201


@app.get("/api/sauvegardes/<nom>")
@admin_complet_requis
def telecharger_sauvegarde(nom):
    if not sauvegardes.nom_valide(nom) or not (sauvegardes.dossier_sauvegardes(DATA_DIR) / nom).exists():
        return jsonify(error="Sauvegarde introuvable"), 404
    journal.ecrire(get_db(), g.user, "a téléchargé une sauvegarde de la base", "securite", {"type": "valeurs", "lignes": [["Fichier", nom]]})
    reponse = send_from_directory(sauvegardes.dossier_sauvegardes(DATA_DIR), nom, as_attachment=True)
    reponse.headers["Cache-Control"] = "no-store"
    return reponse


@app.get("/api/journal")
@admin_complet_requis
def lire_journal():
    try:
        limite = min(max(int(request.args.get("limite", 100)), 1), 300)
        avant_id = int(request.args["avant"]) if request.args.get("avant") else None
    except ValueError:
        return jsonify(error="Paramètre invalide"), 400
    return jsonify(journal.lister(
        get_db(), limite=limite, avant_id=avant_id,
        utilisateur=request.args.get("utilisateur") or None,
        categorie=request.args.get("categorie") or None,
        recherche=(request.args.get("q") or "").strip()[:80] or None,
    ))


# ---------- Assistant du matin (administrateur principal pour l'instant) ----------

def adresse_retour_assistant():
    explicite = os.environ.get("GOOGLE_REDIRECT_URI_ASSISTANT")
    if explicite:
        return explicite
    base = request.url_root.rstrip("/")
    if "127.0.0.1" not in base and "localhost" not in base:
        base = base.replace("http://", "https://", 1)
    return base + "/api/assistant/callback"


def maintenant_paris():
    return datetime.now(assistant_google.PARIS)


def pluriel(n, singulier, pluriel_=None):
    return f"{n} {singulier if n < 2 else (pluriel_ or singulier + 's')}"


def notifier_recap(db, utilisateur_id, recap):
    """Notification « récap prêt » : seulement des totaux, jamais le contenu des mails sur l'écran verrouillé."""
    nb_rdv = len(recap["agenda"]) if recap.get("agenda") is not None else None
    nb_mails = len(recap["mails"]["liste"]) if recap.get("mails") is not None else None
    parties = []
    if nb_rdv is not None:
        parties.append(pluriel(nb_rdv, "rendez-vous") + " aujourd'hui")
    if nb_mails is not None:
        parties.append(pluriel(nb_mails, "mail") + " depuis hier 19h")
    user = db.execute("SELECT * FROM utilisateurs WHERE id = ?", (utilisateur_id,)).fetchone()
    payload = {
        "titre": "Votre récap du jour est prêt",
        "corps": " · ".join(parties) or "Ouvrez l'assistant pour le consulter",
        "nombre": compter_a_traiter(db, user, date_du_jour_paris()) if user else 0,
        "url": "/?vue=assistant",
        "tag": "recap-matin",
    }
    return envoyer_a_utilisateur(db, utilisateur_id, payload)


def boucle_recap_matin():
    while True:
        time.sleep(60)
        db = None
        try:
            db = sqlite3.connect(DB_PATH, timeout=30)
            db.row_factory = sqlite3.Row
            maintenant = maintenant_paris()
            assistant_google.generer_recaps_du_matin(
                db, app.secret_key, maintenant, notifier=lambda uid, recap: notifier_recap(db, uid, recap)
            )
            assistant_google.purger(db, maintenant)
        except Exception:
            app.logger.exception("Assistant du matin : échec de la tâche")
        finally:
            if db is not None:
                db.close()


def demarrer_assistant():
    if assistant_google.est_configure():
        threading.Thread(target=boucle_recap_matin, daemon=True).start()


@app.get("/api/assistant")
@admin_complet_requis
def etat_assistant():
    db = get_db()
    ligne = assistant_google.connexion(db, g.user["id"])
    maintenant = maintenant_paris()
    enregistre = assistant_google.recap_enregistre(db, g.user["id"], maintenant.date()) if ligne else None
    return jsonify(
        configure=assistant_google.est_configure(),
        adresse_retour=adresse_retour_assistant(),
        heure_recap=assistant_google.HEURE_RECAP,
        maintenant=maintenant.isoformat(timespec="minutes"),
        connexion=(
            {"email": ligne["email"], "connecte_le": ligne["connecte_le"], "derniere_erreur": ligne["derniere_erreur"]}
            if ligne else None
        ),
        recap=enregistre["contenu"] if enregistre else None,
        erreur=enregistre["erreur"] if enregistre else None,
    )


@app.get("/api/assistant/connecter")
@admin_complet_requis
def connecter_assistant():
    if not assistant_google.est_configure():
        return jsonify(error="GOOGLE_CLIENT_ID et GOOGLE_CLIENT_SECRET ne sont pas définis sur le serveur"), 400
    etat = secrets.token_urlsafe(24)
    session["assistant_oauth"] = {"etat": etat, "utilisateur_id": g.user["id"]}
    return redirect(assistant_google.url_autorisation(adresse_retour_assistant(), etat))


@app.get("/api/assistant/callback")
@admin_complet_requis
def retour_assistant():
    attendu = session.pop("assistant_oauth", None)
    etat = request.args.get("state", "")

    def retour(statut, detail=""):
        return redirect(f"/?vue=assistant&assistant={statut}" + (f"&detail={quote(detail)}" if detail else ""))

    if not attendu or attendu["utilisateur_id"] != g.user["id"] or not secrets.compare_digest(attendu["etat"], etat):
        return retour("erreur", "Demande de connexion invalide ou expirée, recommencez.")
    if request.args.get("error"):
        return retour("erreur", "Autorisation refusée côté Google.")
    db = get_db()
    try:
        jetons = assistant_google.echanger_code(request.args.get("code", ""), adresse_retour_assistant())
        if not assistant_google.scopes_accordes(jetons):
            return retour("erreur", "Il faut autoriser la lecture de l'agenda ET des mails : recommencez en laissant toutes les cases cochées.")
        if not jetons.get("refresh_token"):
            return retour(
                "erreur",
                "Google n'a pas fourni d'autorisation permanente : retirez l'accès de cette application dans le "
                "compte Google concerné, puis recommencez.",
            )
        email_compte = assistant_google.email_du_compte(jetons["access_token"])
        assistant_google.enregistrer_connexion(db, app.secret_key, g.user["id"], jetons["refresh_token"], email_compte)
    except google_avis.ErreurGoogle as e:
        return retour("erreur", e.message)
    journal.ecrire(db, g.user, "a connecté son compte Google à l'assistant (lecture de l'agenda et des mails)", "securite")
    return retour("ok")


@app.post("/api/assistant/actualiser")
@admin_complet_requis
def actualiser_assistant():
    db = get_db()
    if assistant_google.connexion(db, g.user["id"]) is None:
        return jsonify(error="Connectez d'abord votre compte Google"), 400
    try:
        recap = assistant_google.actualiser(db, app.secret_key, g.user["id"], maintenant_paris())
    except google_avis.ErreurGoogle as e:
        statut = 429 if e.code == "trop_tot" else 502
        return jsonify(error=e.message, code=e.code), statut
    return jsonify(recap=recap)


@app.delete("/api/assistant/connexion")
@admin_complet_requis
def deconnecter_assistant():
    assistant_google.supprimer_connexion(get_db(), app.secret_key, g.user["id"])
    return jsonify(ok=True)


# ---------- Frontend ----------

_version_app_cache = {"mtime": None, "valeur": ""}


def version_app():
    """Empreinte courte de la page de l'application. Elle change à chaque déploiement : chaque page
    chargée la connaît (balise <meta>), et l'appli la compare à celle du serveur pour proposer
    « Nouvelle version disponible » sans jamais recharger de force. Elle couvre la page ET le module du
    scanner (/scan.js) : modifier l'un sans l'autre doit aussi déclencher la proposition."""
    fichiers = [Path(app.static_folder) / "index.html", Path(app.static_folder) / "scan.js"]
    signature = tuple(f.stat().st_mtime_ns for f in fichiers if f.exists())
    if _version_app_cache["mtime"] != signature:
        _version_app_cache["mtime"] = signature
        _version_app_cache["valeur"] = hashlib.sha256(b"".join(f.read_bytes() for f in fichiers if f.exists())).hexdigest()[:12]
    return _version_app_cache["valeur"]


@app.get("/")
def index():
    html = (Path(app.static_folder) / "index.html").read_text(encoding="utf-8").replace("__APP_VERSION__", version_app())
    reponse = Response(html, mimetype="text/html")
    reponse.headers["Cache-Control"] = "no-cache"
    return reponse


@app.get("/api/version")
def api_version():
    reponse = jsonify(version=version_app())
    reponse.headers["Cache-Control"] = "no-store"
    return reponse


# Exécuté à l'import du module : garantit que la base est prête à la fois en local
# (python3 server.py) et en production (gunicorn server:app, qui n'exécute jamais __main__).
init_db()
demarrer_synchro_google()
demarrer_rappels_push()
demarrer_sauvegardes()
demarrer_assistant()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8731, debug=True)
