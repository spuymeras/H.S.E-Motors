"""Journal d'activité : qui a fait quoi, et quand.

Les routes qui modifient des données sont déclarées dans ROUTES. Avant la requête, on photographie
la ligne concernée ; après une réponse réussie, on la relit et on enregistre ce qui a changé (ou, pour
une suppression, tout ce qui a disparu, de quoi la reconstituer). Les mots de passe, la messagerie et
le contenu des états des lieux n'entrent JAMAIS dans le journal.
"""
import json
import logging
from datetime import datetime, timedelta

from flask import g, request

CONSERVATION_JOURS = 400

# Colonnes jamais enregistrées (secrets, contenu privé).
COLONNES_EXCLUES = {"password_hash", "kpi_order", "kpi_reduits", "donnees", "code_hash"}

LIBELLES_COLONNES = {
    "commercial_id": "Commercial", "entreprise_id": "Entreprise", "retro_commercial_id": "Commercial rétrocession",
    "client": "Client", "voiture": "Voiture", "plaque": "Plaque", "date": "Date", "moyen_paiement": "Moyen de paiement",
    "garantie_achat": "Garantie (achat)", "garantie_prix_vendu": "Garantie (prix vendu)", "mandat_total": "Mandat total",
    "frais_intermediation": "Frais d'intermédiation", "nettoyage": "Nettoyage", "commission_agence": "Commission agence",
    "achat_livraison": "Livraison (achat)", "vente_livraison": "Livraison (vente)", "role_commercial": "Rôle du commercial",
    "livre": "Livré", "prix_net_vendeur": "Prix net vendeur", "prix_affiche": "Prix affiché", "date_dernier_appel": "Dernier appel",
    "acces_mandats": "Accès suivi mandat", "nom": "Nom", "identifiant": "Identifiant", "role": "Rôle", "taux": "Taux",
    "actif": "Actif", "objectif_ca_ht_brut": "Objectif CA HT", "couleur": "Couleur", "montant": "Montant", "mois": "Mois", "recurrente": "Chaque mois", "sans_tva": "Sans TVA",
    "marque": "Marque", "modele": "Modèle", "statut": "Statut",
}

CATEGORIES = ("connexion", "creation", "modification", "suppression", "export", "securite")


def _ligne(db, table, cle, valeur):
    if valeur is None:
        return None
    ligne = db.execute(f"SELECT * FROM {table} WHERE {cle} = ?", (valeur,)).fetchone()
    return dict(ligne) if ligne else None


def _nom_de(db, table, identifiant):
    ligne = _ligne(db, table, "id", identifiant)
    if ligne is None:
        return None
    return ligne.get("nom") or ligne.get("identifiant")


def _dossier_txt(r):
    return f"dossier n°{r['id']} ({r['client']} · {r['voiture']})"


def _decrire_suivi(db, r):
    dossier = _ligne(db, "dossiers", "id", r["dossier_id"])
    return f"suivi de vente du {_dossier_txt(dossier)}" if dossier else f"suivi de vente du dossier n°{r['dossier_id']}"


DECRIRE = {
    "dossiers": lambda db, r: _dossier_txt(r),
    "mandats": lambda db, r: f"mandat n°{r['id']} ({(r['marque'] + ' ' + r['modele']).strip()})",
    "commerciaux": lambda db, r: f"commercial « {r['nom']} »",
    "entreprises": lambda db, r: f"entreprise « {r['nom']} »",
    "utilisateurs": lambda db, r: f"compte « {r.get('nom') or r['identifiant']} » ({r['identifiant']})",
    "charges_fixes": lambda db, r: f"charge fixe « {r['nom']} » ({r['mois']})",
    "recherches_clients": lambda db, r: f"recherche client « {(r.get('prenom') or '')} {r.get('nom') or ''} »".replace("  ", " "),
    "avis_google": lambda db, r: f"avis Google de {r['nom_client']} ({r['role']})",
    "suivi_ventes": _decrire_suivi,
    "etats_des_lieux": lambda db, r: f"état des lieux n°{r['id']}",
}

# endpoint -> (verbe, table, paramètre d'URL, colonne clé, mode, catégorie)
# mode : "creer" (identifiant lu dans la réponse), "modifier", "supprimer".
# Quand une « modification » fait disparaître la ligne (mandat vendu), elle est notée comme une suppression.
ROUTES = {
    "create_entreprise": ("a créé l'", "entreprises", None, "id", "creer", "creation"),
    "update_entreprise": ("a modifié l'", "entreprises", "entreprise_id", "id", "modifier", "modification"),
    "modifier_note_google": ("a modifié la note Google de l'", "entreprises", "entreprise_id", "id", "modifier", "modification"),
    "create_commercial": ("a créé le", "commerciaux", None, "id", "creer", "creation"),
    "update_commercial": ("a modifié le", "commerciaux", "commercial_id", "id", "modifier", "modification"),
    "delete_commercial": ("a supprimé le", "commerciaux", "commercial_id", "id", "supprimer", "suppression"),
    "create_animateur": ("a créé le", "utilisateurs", None, "id", "creer", "securite"),
    "create_admin_secondaire": ("a créé le", "utilisateurs", None, "id", "creer", "securite"),
    "update_admin_secondaire": ("a modifié le", "utilisateurs", "utilisateur_id", "id", "modifier", "securite"),
    "delete_admin_secondaire": ("a supprimé le", "utilisateurs", "utilisateur_id", "id", "supprimer", "securite"),
    "update_suivi_vente": ("a modifié le", "suivi_ventes", "dossier_id", "dossier_id", "modifier", "modification"),
    "create_dossier": ("a créé le", "dossiers", None, "id", "creer", "creation"),
    "update_dossier": ("a modifié le", "dossiers", "dossier_id", "id", "modifier", "modification"),
    "delete_dossier": ("a supprimé le", "dossiers", "dossier_id", "id", "supprimer", "suppression"),
    "basculer_livre_dossier": ("a modifié le", "dossiers", "dossier_id", "id", "modifier", "modification"),
    "reporter_dossier_mois_suivant": ("a reporté au mois suivant le", "dossiers", "dossier_id", "id", "modifier", "modification"),
    "create_avis": ("a ajouté l'", "avis_google", None, "id", "creer", "creation"),
    "delete_avis": ("a supprimé l'", "avis_google", "avis_id", "id", "supprimer", "suppression"),
    "create_mandat": ("a créé le", "mandats", None, "id", "creer", "creation"),
    "update_mandat": ("a modifié le", "mandats", "mandat_id", "id", "modifier", "modification"),
    "delete_mandat": ("a supprimé le", "mandats", "mandat_id", "id", "supprimer", "suppression"),
    "mandat_relance": ("a noté une relance sur le", "mandats", "mandat_id", "id", "modifier", "modification"),
    "mandat_vendu": ("a transformé en dossier de vente le", "mandats", "mandat_id", "id", "modifier", "modification"),
    "create_charge_fixe": ("a créé la", "charges_fixes", None, "id", "creer", "creation"),
    "update_charge_fixe": ("a modifié la", "charges_fixes", "charge_id", "id", "modifier", "modification"),
    "delete_charge_fixe": ("a supprimé la", "charges_fixes", "charge_id", "id", "supprimer", "suppression"),
    "create_recherche": ("a créé la", "recherches_clients", None, "id", "creer", "creation"),
    "update_recherche": ("a modifié la", "recherches_clients", "recherche_id", "id", "modifier", "modification"),
    "delete_recherche": ("a supprimé la", "recherches_clients", "recherche_id", "id", "supprimer", "suppression"),
    "terminer_etat_de_lieux": ("a terminé l'", "etats_des_lieux", "edl_id", "id", "modifier", "modification"),
    "supprimer_etat_de_lieux": ("a supprimé l'", "etats_des_lieux", "edl_id", "id", "supprimer", "suppression"),
}

# Routes sans ligne unique à photographier : libellé fixe + quelques champs de la requête (liste blanche).
ROUTES_SIMPLES = {
    "export_excel_complet": ("a exporté tous les dossiers vers Excel", "export", ()),
    "export_excel_maj": ("a exporté les nouveaux dossiers vers Excel", "export", ()),
    "changer_mon_mot_de_passe": ("a changé son mot de passe", "securite", ()),
    "changer_mon_nom": ("a changé son nom affiché", "modification", ("nom",)),
    "update_refacturation_nombre": ("a modifié un nombre de leads en refacturation", "modification", ("categorie", "commercial_id", "mois", "nombre")),
    "update_refacturation_leboncoin": ("a modifié le montant Leboncoin en refacturation", "modification", ("commercial_id", "mois", "montant")),
    "update_refacturation_tarif": ("a modifié un tarif de refacturation", "modification", ("categorie", "prix_unitaire")),
    "deconnecter_google": ("a déconnecté le compte Google d'une entreprise", "securite", ()),
    "deconnecter_assistant": ("a déconnecté son compte Google de l'assistant", "securite", ()),
    "choisir_lieu_google": ("a choisi le lieu Google d'une entreprise", "modification", ()),
}


def _valeur(v):
    if isinstance(v, float) and v == int(v):
        return int(v)
    return v


def _lisible(db, colonne, valeur):
    if valeur in (None, ""):
        return "—"
    if colonne in ("commercial_id", "retro_commercial_id"):
        return _nom_de(db, "commerciaux", valeur) or valeur
    if colonne == "entreprise_id":
        return _nom_de(db, "entreprises", valeur) or valeur
    if colonne in ("recurrente", "sans_tva"):
        return "Oui" if valeur else "Non"
    return _valeur(valeur)


def _libelle_colonne(colonne):
    return LIBELLES_COLONNES.get(colonne) or colonne.replace("_", " ").capitalize()


def _diff(db, avant, apres):
    lignes = []
    for colonne in (apres or avant or {}):
        if colonne in COLONNES_EXCLUES:
            continue
        a, b = (avant or {}).get(colonne), (apres or {}).get(colonne)
        if avant is None and not b:  # ligne créée par la modification : on ignore les valeurs vides
            continue
        if a != b and not (a in (None, "") and b in (None, "")):
            lignes.append([_libelle_colonne(colonne), _lisible(db, colonne, a), _lisible(db, colonne, b)])
    return lignes


def _valeurs(db, ligne):
    return [[_libelle_colonne(c), _lisible(db, c, v)] for c, v in ligne.items() if c not in COLONNES_EXCLUES and v not in (None, "")]


def ecrire(db, utilisateur, libelle, categorie, detail=None, cible_type=None, cible_id=None):
    """Ajoute une entrée. `utilisateur` : ligne de la table utilisateurs, ou None (action anonyme).
    Ne lève jamais : un incident de journal ne doit pas faire échouer l'action qu'il décrit."""
    try:
        _inserer(db, utilisateur, libelle, categorie, detail, cible_type, cible_id)
    except Exception:
        logging.getLogger(__name__).exception("Journal d'activité : écriture impossible")
        try:
            db.rollback()
        except Exception:
            pass


def _inserer(db, utilisateur, libelle, categorie, detail, cible_type, cible_id):
    db.execute(
        """INSERT INTO journal_activite (cree_le, utilisateur_id, utilisateur_nom, role, categorie, libelle, detail, cible_type, cible_id, ip)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            utilisateur["id"] if utilisateur else None,
            (utilisateur["nom"] or utilisateur["identifiant"]) if utilisateur else None,
            utilisateur["role"] if utilisateur else None,
            categorie,
            libelle[:300],
            json.dumps(detail, ensure_ascii=False) if detail else None,
            cible_type,
            cible_id,
            (request.remote_addr or "")[:64] if request else None,
        ),
    )
    db.commit()


def avant_requete(db):
    """Photographie la ligne concernée, avant que la route la modifie ou la supprime."""
    g.journal_avant = None
    spec = ROUTES.get(request.endpoint)
    if spec is None or spec[2] is None:
        return
    _, table, param, cle, mode, _cat = spec
    g.journal_avant = _ligne(db, table, cle, (request.view_args or {}).get(param))


def apres_requete(db, reponse):
    """Enregistre l'action si elle a réussi. Ne doit jamais faire échouer la requête."""
    user = getattr(g, "user", None)
    if user is None or reponse.status_code >= 400:
        return
    endpoint = request.endpoint
    if endpoint in ROUTES_SIMPLES:
        libelle, categorie, champs = ROUTES_SIMPLES[endpoint]
        corps = request.get_json(silent=True)
        corps = corps if isinstance(corps, dict) else {}
        detail = [[_libelle_colonne(c), _lisible(db, c, corps.get(c))] for c in champs if corps.get(c) not in (None, "")]
        if endpoint == "deconnecter_google" or endpoint == "choisir_lieu_google":
            entreprise = _nom_de(db, "entreprises", (request.view_args or {}).get("entreprise_id"))
            if entreprise:
                libelle = f"{libelle} ({entreprise})"
        ecrire(db, user, libelle, categorie, {"type": "valeurs", "lignes": detail} if detail else None)
        return
    spec = ROUTES.get(endpoint)
    if spec is None:
        return
    verbe, table, param, cle, mode, categorie = spec
    decrire = DECRIRE[table]
    avant = getattr(g, "journal_avant", None)
    if mode == "creer":
        corps = reponse.get_json(silent=True) if reponse.is_json else None
        identifiant = corps.get("id") if isinstance(corps, dict) else None
        apres = _ligne(db, table, cle, identifiant)
        if apres is None:
            return
        ecrire(db, user, f"{verbe} {decrire(db, apres)}", categorie, {"type": "valeurs", "lignes": _valeurs(db, apres)}, table, identifiant)
        return
    valeur_cle = (request.view_args or {}).get(param)
    apres = _ligne(db, table, cle, valeur_cle)
    if avant is not None and (mode == "supprimer" or apres is None):
        categorie_finale = categorie if mode == "supprimer" else "modification"
        ecrire(db, user, f"{verbe} {decrire(db, avant)}", categorie_finale, {"type": "valeurs", "lignes": _valeurs(db, avant)}, table, valeur_cle)
        return
    if apres is None:
        return
    lignes = _diff(db, avant, apres)
    if not lignes:
        return
    ecrire(db, user, f"{verbe} {decrire(db, apres)}", categorie, {"type": "diff", "lignes": lignes}, table, valeur_cle)


def purger(db, jours=CONSERVATION_JOURS):
    limite = (datetime.utcnow() - timedelta(days=jours)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("DELETE FROM journal_activite WHERE cree_le < ?", (limite,))
    db.commit()


def lister(db, limite=100, avant_id=None, utilisateur=None, categorie=None, recherche=None):
    conditions, params = [], []
    if avant_id:
        conditions.append("id < ?")
        params.append(avant_id)
    if utilisateur:
        conditions.append("utilisateur_nom = ?")
        params.append(utilisateur)
    if categorie in CATEGORIES:
        conditions.append("categorie = ?")
        params.append(categorie)
    if recherche:
        conditions.append("(libelle LIKE ? OR detail LIKE ?)")
        params += [f"%{recherche}%", f"%{recherche}%"]
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    lignes = db.execute(f"SELECT * FROM journal_activite {where} ORDER BY id DESC LIMIT ?", (*params, limite + 1)).fetchall()
    suivant = lignes[limite - 1]["id"] if len(lignes) > limite else None
    entrees = []
    for r in lignes[:limite]:
        entrees.append({
            "id": r["id"], "cree_le": r["cree_le"], "utilisateur": r["utilisateur_nom"], "role": r["role"],
            "categorie": r["categorie"], "libelle": r["libelle"], "ip": r["ip"],
            "detail": json.loads(r["detail"]) if r["detail"] else None,
        })
    acteurs = [r[0] for r in db.execute("SELECT DISTINCT utilisateur_nom FROM journal_activite WHERE utilisateur_nom IS NOT NULL ORDER BY utilisateur_nom")]
    return {"entrees": entrees, "suivant": suivant, "acteurs": acteurs}
