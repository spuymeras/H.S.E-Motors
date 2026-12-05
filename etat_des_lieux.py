"""États des lieux de réception de véhicule : modèle de formulaire, traitement des images
et génération du PDF.

Ce module ne touche ni à la base ni à Flask : il reçoit des données et renvoie des octets,
server.py s'occupe des routes, des droits et du stockage.
"""
import hashlib
import io
import json
import re
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    HRFlowable,
    Image as RLImage,
    KeepTogether,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

try:
    from zoneinfo import ZoneInfo

    FUSEAU_PARIS = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover - tzdata absent
    FUSEAU_PARIS = None

# Les photos sont réduites côté téléphone, puis revérifiées et ré-encodées ici : on ne fait
# jamais confiance au fichier reçu (format, taille, métadonnées GPS/EXIF retirées).
PHOTO_COTE_MAX = 1600
PHOTO_PDF_COTE_MAX = 1000
Image.MAX_IMAGE_PIXELS = 60_000_000

# Identité visuelle des documents : toutes les agences sont des Transakauto, avec le même rose.
MARQUE = "Transakauto"
ROSE = "#ED028C"
ROSE_PALE = "#FDE6F3"
NOIR_BANDEAU = "#000002"  # même teinte que le fond du logo, pour qu'il s'y fonde
LOGO_PATH = Path(__file__).resolve().parent / "etat_des_lieux_logo.png"


def nom_agence(nom):
    """« Nantes Nord » -> « Transakauto Nantes Nord » (sans doubler le préfixe s'il y est déjà)."""
    nom = (nom or "").strip()
    return nom if nom.lower().startswith(MARQUE.lower()) else f"{MARQUE} {nom}".strip()


OUI_NON = ["Oui", "Non", "Sans objet"]

PHOTOS_OBLIGATOIRES = [
    ("avant_gauche", "Avant gauche"),
    ("avant_droit", "Avant droit"),
    ("arriere_gauche", "Arrière gauche"),
    ("arriere_droit", "Arrière droit"),
    # Roues : pour chacune, la jante puis la mesure du pneu (profondeur de sculpture).
    ("jante_avant_gauche", "Jante avant gauche"),
    ("pneu_avant_gauche", "Mesure pneu avant gauche"),
    ("jante_avant_droit", "Jante avant droit"),
    ("pneu_avant_droit", "Mesure pneu avant droit"),
    ("jante_arriere_gauche", "Jante arrière gauche"),
    ("pneu_arriere_gauche", "Mesure pneu arrière gauche"),
    ("jante_arriere_droit", "Jante arrière droit"),
    ("pneu_arriere_droit", "Mesure pneu arrière droit"),
    ("compteur", "Compteur allumé (km et voyants)"),
    ("interieur_avant", "Intérieur avant"),
    ("interieur_arriere", "Intérieur arrière"),
    ("coffre", "Coffre"),
]
PHOTOS_FACULTATIVES = [
    ("toit", "Toit"),
    ("vin", "Plaque constructeur (VIN)"),
]

SECTIONS = [
    {
        "id": "cles",
        "titre": "Clés",
        "items": [
            {"id": "nb_cles", "libelle": "Nombre de clés remises", "options": ["1", "2", "3 ou plus"]},
        ],
    },
    {
        "id": "accessoires",
        "titre": "Accessoires",
        "items": [
            {"id": "ecrou_antivol", "libelle": "Écrou antivol", "options": OUI_NON},
            {"id": "roue_secours", "libelle": "Roue de secours ou kit anti-crevaison", "options": OUI_NON},
        ],
    },
    {
        "id": "documents",
        "titre": "Documents remis",
        "items": [
            {"id": "carte_grise_remise", "libelle": "Carte grise", "options": OUI_NON},
            {"id": "controle_technique", "libelle": "Contrôle technique de moins de 6 mois", "options": OUI_NON},
            {"id": "carnet_entretien", "libelle": "Carnet d'entretien", "options": OUI_NON},
            {"id": "factures_entretien", "libelle": "Factures d'entretien", "options": OUI_NON},
        ],
    },
    {
        "id": "etat",
        "titre": "État général",
        "items": [
            {"id": "carburant", "libelle": "Niveau de carburant", "options": ["Vide", "¼", "½", "¾", "Plein"]},
            {"id": "voyants", "libelle": "Voyant allumé au tableau de bord", "options": ["Non", "Oui"], "precision": True},
            {"id": "pare_brise", "libelle": "Pare-brise et vitres", "options": ["Intacts", "Impact", "Fissure"]},
            {"id": "climatisation", "libelle": "Climatisation", "options": ["Fonctionne", "Ne fonctionne pas", "Absente"]},
        ],
    },
]

ZONES_DEGATS = [
    "Pare-chocs avant", "Pare-chocs arrière", "Capot", "Toit", "Hayon / coffre",
    "Aile avant gauche", "Aile avant droite", "Aile arrière gauche", "Aile arrière droite",
    "Porte avant gauche", "Porte avant droite", "Porte arrière gauche", "Porte arrière droite",
    "Pare-brise", "Lunette arrière", "Vitres latérales", "Rétroviseur gauche", "Rétroviseur droit",
    "Jantes / pneus", "Phares / feux", "Intérieur", "Autre",
]
TYPES_DEGATS = [
    "Rayure", "Rayure profonde", "Choc / bosse", "Impact / éclat", "Rouille",
    "Peinture abîmée", "Pièce cassée", "Autre",
]

MENTION = (
    "Le vendeur et l'agent commercial certifient que l'état du véhicule décrit dans ce document, "
    "ainsi que les clés, accessoires et documents listés, correspondent à ce qui a été constaté "
    "lors de la réception du véhicule, à la date et à l'heure indiquées. Les photographies jointes "
    "font partie intégrante du présent état des lieux. Les données personnelles saisies servent "
    "uniquement à établir ce document et ne sont pas conservées sur la plateforme au-delà de 7 jours."
)

MAX_DEGATS = 30
CLES_SIGNATURES = ("signature_vendeur", "signature_agent")
_MOTIF_CLE_DEGAT = re.compile(r"^degat_\d{1,3}$")


def modele():
    """Description complète du formulaire, envoyée au navigateur pour qu'il construise l'écran
    à partir de la même source que la validation et le PDF."""
    return {
        "photos_obligatoires": [{"cle": c, "libelle": l} for c, l in PHOTOS_OBLIGATOIRES],
        "photos_facultatives": [{"cle": c, "libelle": l} for c, l in PHOTOS_FACULTATIVES],
        "sections": SECTIONS,
        "zones_degats": ZONES_DEGATS,
        "types_degats": TYPES_DEGATS,
        "mention": MENTION,
        "max_degats": MAX_DEGATS,
    }


def cle_fichier_valide(cle):
    connues = {c for c, _ in PHOTOS_OBLIGATOIRES} | {c for c, _ in PHOTOS_FACULTATIVES}
    return cle in connues or cle in CLES_SIGNATURES or bool(_MOTIF_CLE_DEGAT.match(cle))


def est_signature(cle):
    return cle in CLES_SIGNATURES


# ---------- Données du formulaire ----------

def _texte(valeur, longueur):
    return str(valeur or "").strip()[:longueur]


def nettoyer_donnees(brut):
    """Ne garde que les champs connus, avec des types et des longueurs sûrs."""
    brut = brut if isinstance(brut, dict) else {}
    vehicule = brut.get("vehicule") if isinstance(brut.get("vehicule"), dict) else {}
    vendeur = brut.get("vendeur") if isinstance(brut.get("vendeur"), dict) else {}
    controles_bruts = brut.get("controles") if isinstance(brut.get("controles"), dict) else {}
    precisions_brutes = brut.get("precisions") if isinstance(brut.get("precisions"), dict) else {}

    controles = {}
    precisions = {}
    for section in SECTIONS:
        for item in section["items"]:
            valeur = controles_bruts.get(item["id"])
            if valeur in item["options"]:
                controles[item["id"]] = valeur
            if item.get("precision"):
                precisions[item["id"]] = _texte(precisions_brutes.get(item["id"]), 200)

    degats = []
    ids_vus = set()
    for d in (brut.get("degats") if isinstance(brut.get("degats"), list) else [])[:MAX_DEGATS]:
        if not isinstance(d, dict):
            continue
        try:
            did = int(d.get("id"))
        except (TypeError, ValueError):
            continue
        if not 0 <= did <= 999 or did in ids_vus:
            continue
        ids_vus.add(did)
        zone = d.get("zone") if d.get("zone") in ZONES_DEGATS else ""
        type_ = d.get("type") if d.get("type") in TYPES_DEGATS else ""
        degats.append({"id": did, "zone": zone, "type": type_, "commentaire": _texte(d.get("commentaire"), 300)})

    return {
        "vehicule": {
            "plaque": _texte(vehicule.get("plaque"), 20).upper(),
            "marque_modele": _texte(vehicule.get("marque_modele"), 80),
            "km": _texte(vehicule.get("km"), 12),
        },
        "vendeur": {
            "nom": _texte(vendeur.get("nom"), 60),
            "prenom": _texte(vendeur.get("prenom"), 60),
        },
        "controles": controles,
        "precisions": precisions,
        "degats": degats,
        # « Aucun dégât » n'a de sens que s'il n'y a aucun dégât saisi : jamais les deux à la fois.
        "aucun_degat": bool(brut.get("aucun_degat")) and not degats,
        "remarques": _texte(brut.get("remarques"), 1500),
        "refus_signature": bool(brut.get("refus_signature")),
        "motif_refus": _texte(brut.get("motif_refus"), 300),
    }


def donnees_vides():
    return nettoyer_donnees({})


def elements_manquants(donnees, fichiers_presents):
    """Liste lisible de ce qu'il reste à compléter (vide = l'état des lieux peut être validé)."""
    manque = []
    v, ven = donnees["vehicule"], donnees["vendeur"]
    if not v["plaque"]:
        manque.append("Plaque d'immatriculation")
    if not v["marque_modele"]:
        manque.append("Marque et modèle")
    if not v["km"]:
        manque.append("Kilométrage")
    elif not any(c.isdigit() for c in v["km"]):
        manque.append("Kilométrage : indiquez un nombre")
    if not ven["nom"]:
        manque.append("Nom du vendeur")
    if not ven["prenom"]:
        manque.append("Prénom du vendeur")

    for cle, libelle in PHOTOS_OBLIGATOIRES:
        if cle not in fichiers_presents:
            manque.append(f"Photo : {libelle}")

    for section in SECTIONS:
        for item in section["items"]:
            if item["id"] not in donnees["controles"]:
                manque.append(f"{section['titre']} : {item['libelle']}")

    if not donnees["degats"] and not donnees["aucun_degat"]:
        manque.append("Dégâts : ajoutez-en ou cochez « Aucun dégât constaté »")
    for i, d in enumerate(donnees["degats"], start=1):
        if not d["zone"] or not d["type"]:
            manque.append(f"Dégât {i} : zone et type")
        if f"degat_{d['id']}" not in fichiers_presents:
            manque.append(f"Dégât {i} : photo")

    if donnees["refus_signature"]:
        if not donnees["motif_refus"]:
            manque.append("Motif du refus de signer")
    elif "signature_vendeur" not in fichiers_presents:
        manque.append("Signature du vendeur")
    if "signature_agent" not in fichiers_presents:
        manque.append("Signature de l'agent commercial")
    return manque


# ---------- Images ----------

def traiter_photo(octets, cote_max=PHOTO_COTE_MAX, qualite=75):
    """Vérifie que le fichier est bien une image, la redresse selon son orientation, la
    réduit et la ré-encode en JPEG (ce qui retire aussi les métadonnées, GPS compris)."""
    try:
        with Image.open(io.BytesIO(octets)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((cote_max, cote_max), Image.LANCZOS)
            sortie = io.BytesIO()
            img.save(sortie, "JPEG", quality=qualite, optimize=True)
            return sortie.getvalue()
    except Exception as e:  # image illisible, corrompue ou trop grande
        raise ValueError("Image invalide") from e


def traiter_signature(octets):
    """Signature dessinée au doigt : PNG réduit, composé sur fond blanc."""
    try:
        with Image.open(io.BytesIO(octets)) as img:
            img.load()
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                fond = Image.new("RGB", img.size, (255, 255, 255))
                fond.paste(img, mask=img.split()[-1])
                img = fond
            else:
                img = img.convert("RGB")
            img.thumbnail((700, 350), Image.LANCZOS)
            sortie = io.BytesIO()
            img.convert("L").save(sortie, "PNG", optimize=True)
            return sortie.getvalue()
    except Exception as e:
        raise ValueError("Signature invalide") from e


# ---------- PDF ----------

def _heure_paris(iso_utc):
    try:
        instant = datetime.fromisoformat(iso_utc)
    except (TypeError, ValueError):
        return ""
    if FUSEAU_PARIS is not None:
        from datetime import timezone

        instant = instant.replace(tzinfo=timezone.utc).astimezone(FUSEAU_PARIS)
    return instant.strftime("%d/%m/%Y à %H:%M")


def _couleur(hexa):
    try:
        return colors.HexColor(hexa)
    except Exception:
        return colors.HexColor("#1f2a44")


def _image_pdf(octets, largeur_max, hauteur_max, cote_max=PHOTO_PDF_COTE_MAX, qualite=70):
    """Photo allégée pour le PDF, mise à l'échelle dans un cadre sans déformation."""
    allegee = traiter_photo(octets, cote_max=cote_max, qualite=qualite)
    with Image.open(io.BytesIO(allegee)) as img:
        l, h = img.size
    echelle = min(largeur_max / l, hauteur_max / h)
    return RLImage(io.BytesIO(allegee), width=l * echelle, height=h * echelle)


def empreinte(donnees, fichiers):
    """Empreinte SHA-256 des données et des fichiers : elle prouve que le PDF correspond bien
    à ce qui a été saisi et photographié."""
    h = hashlib.sha256()
    h.update(json.dumps(donnees, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    for cle in sorted(fichiers):
        h.update(cle.encode("utf-8"))
        h.update(fichiers[cle])
    return h.hexdigest()


def generer_pdf(meta, donnees, fichiers):
    """meta : numero, entreprise_nom, entreprise_adresse, agent_nom, cree_le, termine_le.
    fichiers : {cle: octets} (photos JPEG et signatures PNG déjà traitées)."""
    couleur = colors.HexColor(ROSE)
    gris = colors.HexColor("#555555")
    clair = colors.HexColor(ROSE_PALE)
    trait = colors.HexColor("#d5d8de")
    noir = colors.HexColor(NOIR_BANDEAU)
    agence = nom_agence(meta["entreprise_nom"])
    adresse = (meta.get("entreprise_adresse") or "").strip()

    st_agence = ParagraphStyle("agence", fontName="Helvetica-Bold", fontSize=20, textColor=colors.white, leading=23, alignment=2)
    st_adresse = ParagraphStyle("adresse", fontName="Helvetica", fontSize=8.5, textColor=colors.HexColor("#d9d9de"), leading=11, alignment=2)
    st_titre = ParagraphStyle("titre", fontName="Helvetica-Bold", fontSize=13, textColor=colors.HexColor("#111111"), leading=16)
    st_meta = ParagraphStyle("meta", fontName="Helvetica", fontSize=8.5, textColor=colors.HexColor("#555555"), leading=11, alignment=2)
    st_h = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11, textColor=couleur, spaceBefore=12, spaceAfter=2)
    st_txt = ParagraphStyle("txt", fontName="Helvetica", fontSize=8.5, leading=11)
    st_gras = ParagraphStyle("gras", parent=st_txt, fontName="Helvetica-Bold")
    st_leg = ParagraphStyle("leg", parent=st_txt, fontSize=7.5, textColor=gris, alignment=TA_CENTER)
    st_petit = ParagraphStyle("petit", parent=st_txt, fontSize=7.5, textColor=gris, leading=10)

    def p(texte, style=st_txt):
        texte = str(texte or "—").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return Paragraph(texte, style)

    def titre_section(texte):
        return [Paragraph(texte, st_h), HRFlowable(width="100%", thickness=0.9, color=couleur, spaceAfter=5)]

    largeur = A4[0] - 3 * cm
    histoire = []

    # Bandeau noir : logo Transakauto à gauche, « Transakauto <agence> » en grand et adresse à droite
    logo = None
    if LOGO_PATH.exists():
        with Image.open(LOGO_PATH) as img:
            lw, lh = img.size
        logo = RLImage(str(LOGO_PATH), width=6.2 * cm, height=6.2 * cm * lh / lw)
    bloc_agence = [p(agence, st_agence)]
    if adresse:
        bloc_agence.append(p(adresse, st_adresse))
    entete = Table([[logo or "", bloc_agence]], colWidths=[largeur * 0.38, largeur * 0.62])
    entete.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), noir),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 14), ("RIGHTPADDING", (0, 0), (-1, -1), 14),
        ("TOPPADDING", (0, 0), (-1, -1), 14), ("BOTTOMPADDING", (0, 0), (-1, -1), 14),
        ("LINEBELOW", (0, 0), (-1, -1), 4, couleur),
    ]))
    histoire.append(entete)
    histoire.append(Spacer(1, 10))

    titre = Table(
        [[p("ÉTAT DES LIEUX DE RÉCEPTION DU VÉHICULE", st_titre),
          [p(f"N° {meta['numero']}", st_meta), p(f"Établi le {_heure_paris(meta['termine_le'])}", st_meta)]]],
        colWidths=[largeur * 0.62, largeur * 0.38],
    )
    titre.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    histoire.append(titre)

    def grille(lignes, colonnes_largeurs):
        t = Table(lignes, colWidths=colonnes_largeurs)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, trait),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        return t

    # Identification
    v, ven = donnees["vehicule"], donnees["vendeur"]
    histoire.extend(titre_section("Identification"))
    l4 = [largeur * 0.17, largeur * 0.33, largeur * 0.17, largeur * 0.33]
    ident = grille([
        [p("Plaque", st_gras), p(v["plaque"]), p("Marque et modèle", st_gras), p(v["marque_modele"])],
        [p("Kilométrage", st_gras), p(f"{v['km']} km" if v["km"] else ""), p("Agent commercial", st_gras), p(meta["agent_nom"])],
        [p("Vendeur", st_gras), p(f"{ven['prenom']} {ven['nom']}".strip()), p("Réception commencée", st_gras), p(_heure_paris(meta["cree_le"]))],
    ], l4)
    ident.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, -1), clair), ("BACKGROUND", (2, 0), (2, -1), clair)]))
    histoire.append(ident)

    # Contrôles : deux colonnes de libellé/réponse pour tenir sur peu de pages
    for section in SECTIONS:
        histoire.extend(titre_section(section["titre"]))
        cellules = []
        for item in section["items"]:
            reponse = donnees["controles"].get(item["id"], "")
            precision = donnees["precisions"].get(item["id"], "") if item.get("precision") and reponse == "Oui" else ""
            cellules.append((item["libelle"], reponse + (f" ({precision})" if precision else "")))
        if len(cellules) % 2:
            cellules.append(("", ""))
        lignes = []
        for i in range(0, len(cellules), 2):
            (a, ar), (b, br) = cellules[i], cellules[i + 1]
            lignes.append([p(a), p(ar, st_gras), p(b) if b else "", p(br, st_gras) if b else ""])
        t = grille(lignes, [largeur * 0.30, largeur * 0.20, largeur * 0.30, largeur * 0.20])
        histoire.append(t)

    # Dégâts
    histoire.extend(titre_section("Dégâts constatés"))
    if donnees["degats"]:
        lignes = [[p("Zone", st_gras), p("Type", st_gras), p("Commentaire", st_gras), p("Photo", st_gras)]]
        for d in donnees["degats"]:
            photo = fichiers.get(f"degat_{d['id']}")
            cellule_photo = _image_pdf(photo, 3.6 * cm, 2.6 * cm, cote_max=700, qualite=65) if photo else ""
            lignes.append([p(d["zone"]), p(d["type"]), p(d["commentaire"] or ""), cellule_photo])
        t = grille(lignes, [largeur * 0.22, largeur * 0.18, largeur * 0.32, largeur * 0.28])
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), clair)]))
        histoire.append(t)
    else:
        histoire.append(p("Aucun dégât constaté."))

    if donnees["remarques"]:
        histoire.extend(titre_section("Remarques"))
        histoire.append(p(donnees["remarques"]))

    # Photos
    photos = [(c, l) for c, l in PHOTOS_OBLIGATOIRES + PHOTOS_FACULTATIVES if c in fichiers]
    largeur_cellule = largeur / 3
    rangee = []
    lignes_photos = []
    for cle, libelle in photos:
        image = _image_pdf(fichiers[cle], largeur_cellule - 0.4 * cm, 5.2 * cm)
        rangee.append([image, Paragraph(libelle, st_leg)])
        if len(rangee) == 3:
            lignes_photos.append(rangee)
            rangee = []
    if rangee:
        while len(rangee) < 3:
            rangee.append("")
        lignes_photos.append(rangee)
    for numero_rangee, rangee in enumerate(lignes_photos):
        t = Table([rangee], colWidths=[largeur_cellule] * 3)
        t.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        # Le titre « Photographies » reste solidaire de la première rangée (jamais seul en bas de page).
        histoire.append(KeepTogether((titre_section("Photographies") if numero_rangee == 0 else []) + [t]))

    # Mention et signatures
    bloc_signatures = [*titre_section("Validation"), Paragraph(MENTION, st_petit), Spacer(1, 8)]

    def cellule_signature(titre, nom, cle, refus=False):
        contenu = [Paragraph(titre, st_gras), Paragraph(nom or "—", st_txt), Spacer(1, 4)]
        if refus:
            contenu.append(Paragraph("A refusé de signer.", st_txt))
            if donnees["motif_refus"]:
                contenu.append(Paragraph(f"Motif : {donnees['motif_refus']}".replace("&", "&amp;").replace("<", "&lt;"), st_petit))
        elif cle in fichiers:
            with Image.open(io.BytesIO(fichiers[cle])) as img:
                l, h = img.size
            echelle = min((largeur / 2 - 1.2 * cm) / l, 2.6 * cm / h)
            contenu.append(RLImage(io.BytesIO(fichiers[cle]), width=l * echelle, height=h * echelle))
        contenu.append(Spacer(1, 3))
        contenu.append(Paragraph(f"Le {_heure_paris(meta['termine_le'])}", st_petit))
        return contenu

    t = Table(
        [[
            cellule_signature("Le vendeur", f"{ven['prenom']} {ven['nom']}".strip(), "signature_vendeur", donnees["refus_signature"]),
            cellule_signature("L'agent commercial", meta["agent_nom"], "signature_agent"),
        ]],
        colWidths=[largeur / 2, largeur / 2],
    )
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (0, 0), 0.4, trait), ("BOX", (1, 0), (1, 0), 0.4, trait),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    bloc_signatures.append(t)
    histoire.append(KeepTogether(bloc_signatures))

    marque_empreinte = empreinte(donnees, fichiers)[:24]

    def pied(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(couleur)
        canvas.setLineWidth(1.2)
        canvas.line(1.5 * cm, 1.35 * cm, A4[0] - 1.5 * cm, 1.35 * cm)
        canvas.setFont("Helvetica-Bold", 7.5)
        canvas.setFillColor(colors.HexColor("#222222"))
        canvas.drawString(1.5 * cm, 0.95 * cm, agence + (f" — {adresse}" if adresse else ""))
        canvas.setFont("Helvetica", 6.5)
        canvas.setFillColor(gris)
        canvas.drawString(1.5 * cm, 0.55 * cm, f"État des lieux {meta['numero']} — Empreinte {marque_empreinte}")
        canvas.setFont("Helvetica", 7.5)
        canvas.drawRightString(A4[0] - 1.5 * cm, 0.95 * cm, f"Page {doc.page}")
        canvas.restoreState()

    sortie = io.BytesIO()
    doc = BaseDocTemplate(
        sortie, pagesize=A4, leftMargin=1.5 * cm, rightMargin=1.5 * cm, topMargin=1.5 * cm, bottomMargin=1.6 * cm,
        title=f"État des lieux {meta['numero']}", author=agence,
    )
    # Cadre sans marge interne : titres, tableaux et textes partagent exactement le même alignement.
    cadre = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="page",
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="page", frames=[cadre], onPage=pied)])
    doc.build(histoire)
    return sortie.getvalue()
