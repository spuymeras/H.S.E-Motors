// Scanner de documents : détection des bords, redressement, nettoyage de l'image et fabrication du PDF.
// Tout se passe sur le téléphone : aucune image n'est envoyée au serveur. Fonctions pures (tableaux RGBA
// { data, width, height } en entrée et en sortie), sans accès au DOM, pour pouvoir les tester isolément.

// ---------- Outils ----------

const borner = (x, min, max) => (x < min ? min : x > max ? max : x);
const distance = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);

export function niveauxDeGris(rgba, w, h) {
  const gris = new Uint8Array(w * h);
  for (let i = 0, j = 0; i < gris.length; i++, j += 4) {
    gris[i] = (rgba[j] * 299 + rgba[j + 1] * 587 + rgba[j + 2] * 114) / 1000;
  }
  return gris;
}

// Flou « boîte » séparable (sommes glissantes) : rapide, suffisant pour lisser avant le seuillage.
function flouBoite(src, w, h, rayon) {
  if (rayon < 1) return Uint8Array.from(src);
  const tmp = new Float32Array(w * h);
  const sortie = new Uint8Array(w * h);
  const taille = 2 * rayon + 1;
  for (let y = 0; y < h; y++) {
    let somme = 0;
    const ligne = y * w;
    for (let k = -rayon; k <= rayon; k++) somme += src[ligne + borner(k, 0, w - 1)];
    for (let x = 0; x < w; x++) {
      tmp[ligne + x] = somme / taille;
      somme += src[ligne + borner(x + rayon + 1, 0, w - 1)] - src[ligne + borner(x - rayon, 0, w - 1)];
    }
  }
  for (let x = 0; x < w; x++) {
    let somme = 0;
    for (let k = -rayon; k <= rayon; k++) somme += tmp[borner(k, 0, h - 1) * w + x];
    for (let y = 0; y < h; y++) {
      sortie[y * w + x] = somme / taille;
      somme += tmp[borner(y + rayon + 1, 0, h - 1) * w + x] - tmp[borner(y - rayon, 0, h - 1) * w + x];
    }
  }
  return sortie;
}

// Seuil d'Otsu : sépare au mieux le papier (clair) du fond (plus sombre).
function seuilOtsu(gris) {
  const histo = new Float64Array(256);
  for (let i = 0; i < gris.length; i++) histo[gris[i]]++;
  const total = gris.length;
  let sommeTotale = 0;
  for (let t = 0; t < 256; t++) sommeTotale += t * histo[t];
  let sommeFond = 0, poidsFond = 0, meilleur = 0, seuil = 127;
  for (let t = 0; t < 256; t++) {
    poidsFond += histo[t];
    if (poidsFond === 0) continue;
    const poidsPremierPlan = total - poidsFond;
    if (poidsPremierPlan === 0) break;
    sommeFond += t * histo[t];
    const ecart = sommeFond / poidsFond - (sommeTotale - sommeFond) / poidsPremierPlan;
    const variance = poidsFond * poidsPremierPlan * ecart * ecart;
    if (variance > meilleur) { meilleur = variance; seuil = t; }
  }
  return seuil;
}

// ---------- Détection des coins ----------

// Remet quatre points dans l'ordre haut-gauche, haut-droite, bas-droite, bas-gauche, quel que soit l'ordre reçu.
export function ordonnerCoins(points) {
  const cx = points.reduce((s, p) => s + p[0], 0) / 4;
  const cy = points.reduce((s, p) => s + p[1], 0) / 4;
  const tries = [...points].sort((a, b) => Math.atan2(a[1] - cy, a[0] - cx) - Math.atan2(b[1] - cy, b[0] - cx));
  // tri par angle (sens horaire à l'écran, l'axe y descend) : on repart du point en haut à gauche
  let depart = 0, mini = Infinity;
  tries.forEach((p, i) => { const s = p[0] + p[1]; if (s < mini) { mini = s; depart = i; } });
  return [0, 1, 2, 3].map((i) => tries[(depart + i) % 4]);
}

function aireQuadrilatere(q) {
  let s = 0;
  for (let i = 0; i < 4; i++) { const a = q[i], b = q[(i + 1) % 4]; s += a[0] * b[1] - b[0] * a[1]; }
  return Math.abs(s) / 2;
}

function estConvexe(q) {
  let signe = 0;
  for (let i = 0; i < 4; i++) {
    const a = q[i], b = q[(i + 1) % 4], c = q[(i + 2) % 4];
    const croix = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]);
    if (croix === 0) return false;
    if (signe === 0) signe = Math.sign(croix);
    else if (Math.sign(croix) !== signe) return false;
  }
  return true;
}

export function coinsParDefaut(w, h, marge = 0.05) {
  const mx = w * marge, my = h * marge;
  return [[mx, my], [w - mx, my], [w - mx, h - my], [mx, h - my]];
}

// Cherche le plus grand ensemble clair (le papier) et en déduit ses quatre coins. `fiable` est faux quand rien
// de convaincant n'est trouvé : l'appelant propose alors un cadre par défaut que l'utilisateur ajuste.
export function detecterCoins(rgba, w, h) {
  const gris = flouBoite(niveauxDeGris(rgba, w, h), w, h, 2);
  const seuil = seuilOtsu(gris);
  const masque = new Uint8Array(w * h);
  let clairs = 0;
  for (let i = 0; i < gris.length; i++) if (gris[i] > seuil) { masque[i] = 1; clairs++; }
  const fraction = clairs / gris.length;
  const echec = { coins: coinsParDefaut(w, h), fiable: false };
  if (fraction < 0.1 || fraction > 0.95) return echec;

  const etiquettes = new Int32Array(w * h);
  const pile = new Int32Array(w * h);
  let meilleure = null;
  let numero = 0;
  for (let depart = 0; depart < masque.length; depart++) {
    if (!masque[depart] || etiquettes[depart]) continue;
    numero++;
    let sommet = 0, aire = 0;
    pile[sommet++] = depart; etiquettes[depart] = numero;
    let minS = Infinity, maxS = -Infinity, minD = Infinity, maxD = -Infinity;
    let pHG, pBD, pHD, pBG;
    while (sommet > 0) {
      const p = pile[--sommet];
      const x = p % w, y = (p - x) / w;
      aire++;
      const s = x + y, d = x - y;
      if (s < minS) { minS = s; pHG = [x, y]; }
      if (s > maxS) { maxS = s; pBD = [x, y]; }
      if (d > maxD) { maxD = d; pHD = [x, y]; }
      if (d < minD) { minD = d; pBG = [x, y]; }
      if (x > 0 && masque[p - 1] && !etiquettes[p - 1]) { etiquettes[p - 1] = numero; pile[sommet++] = p - 1; }
      if (x < w - 1 && masque[p + 1] && !etiquettes[p + 1]) { etiquettes[p + 1] = numero; pile[sommet++] = p + 1; }
      if (y > 0 && masque[p - w] && !etiquettes[p - w]) { etiquettes[p - w] = numero; pile[sommet++] = p - w; }
      if (y < h - 1 && masque[p + w] && !etiquettes[p + w]) { etiquettes[p + w] = numero; pile[sommet++] = p + w; }
    }
    if (!meilleure || aire > meilleure.aire) meilleure = { aire, coins: [pHG, pHD, pBD, pBG] };
  }
  if (!meilleure || meilleure.aire < w * h * 0.12) return echec;
  const q = meilleure.coins;
  const petitCote = Math.min(w, h);
  const cotes = [0, 1, 2, 3].map((i) => distance(q[i], q[(i + 1) % 4]));
  if (!estConvexe(q) || Math.min(...cotes) < petitCote * 0.1 || aireQuadrilatere(q) < w * h * 0.12) return echec;
  return { coins: q, fiable: true };
}

// ---------- Redressement (perspective) ----------

// Résout le système 8x8 qui donne l'homographie envoyant les 4 points `de` sur les 4 points `vers`.
function homographie(de, vers) {
  const m = [];
  for (let i = 0; i < 4; i++) {
    const [x, y] = de[i], [u, v] = vers[i];
    m.push([x, y, 1, 0, 0, 0, -u * x, -u * y, u]);
    m.push([0, 0, 0, x, y, 1, -v * x, -v * y, v]);
  }
  for (let c = 0; c < 8; c++) {
    let pivot = c;
    for (let r = c + 1; r < 8; r++) if (Math.abs(m[r][c]) > Math.abs(m[pivot][c])) pivot = r;
    [m[c], m[pivot]] = [m[pivot], m[c]];
    if (Math.abs(m[c][c]) < 1e-12) return null;
    for (let r = 0; r < 8; r++) {
      if (r === c) continue;
      const f = m[r][c] / m[c][c];
      for (let k = c; k < 9; k++) m[r][k] -= f * m[c][k];
    }
  }
  return m.map((ligne, i) => ligne[8] / ligne[i]);
}

// Taille de la page redressée, d'après la longueur réelle des côtés du quadrilatère (en pixels de la photo).
// Une feuille proche d'un A4 (à 10 % près, à cause de la perspective) est calée exactement sur ses proportions.
export const RATIO_A4 = 297 / 210;
export function tailleRedressee(coins, tailleMax = 2339) {
  const [hg, hd, bd, bg] = coins;
  let largeur = Math.max(distance(hg, hd), distance(bg, bd));
  let hauteur = Math.max(distance(hg, bg), distance(hd, bd));
  const long = Math.max(largeur, hauteur), court = Math.min(largeur, hauteur);
  if (court > 0 && Math.abs(long / court - RATIO_A4) / RATIO_A4 < 0.1) {
    if (hauteur >= largeur) largeur = hauteur / RATIO_A4;
    else hauteur = largeur / RATIO_A4;
  }
  const echelle = Math.min(1, tailleMax / Math.max(largeur, hauteur, 1));
  return { largeur: Math.max(32, Math.round(largeur * echelle)), hauteur: Math.max(32, Math.round(hauteur * echelle)) };
}

// Redresse le document : la page sort droite, à plat, rognée sur ses bords.
export function redresser(source, coins, tailleMax = 2339) {
  const { largeur, hauteur } = tailleRedressee(coins, tailleMax);
  const [hg, hd, bd, bg] = coins;
  // Homographie « page redressée -> photo »
  // On rogne 0,5 % sur chaque bord : le contour de la feuille est souvent un peu flou ou grignoté par l'ombre du fond.
  const cx = (hg[0] + hd[0] + bd[0] + bg[0]) / 4, cy = (hg[1] + hd[1] + bd[1] + bg[1]) / 4;
  const rentrer = (p) => [cx + (p[0] - cx) * 0.99, cy + (p[1] - cy) * 0.99];
  const hm = homographie([[0, 0], [largeur, 0], [largeur, hauteur], [0, hauteur]], [hg, hd, bd, bg].map(rentrer));
  if (!hm) throw new Error("Cadrage invalide : les quatre coins ne forment pas un document");
  const [a, b, c, d, e, f, g, hh] = hm;
  const sortie = new Uint8ClampedArray(largeur * hauteur * 4);
  const src = source.data, sw = source.width, sh = source.height;
  let o = 0;
  for (let v = 0; v < hauteur; v++) {
    for (let u = 0; u < largeur; u++, o += 4) {
      const den = g * u + hh * v + 1;
      let x = (a * u + b * v + c) / den, y = (d * u + e * v + f) / den;
      x = borner(x, 0, sw - 1.001); y = borner(y, 0, sh - 1.001);
      const x0 = x | 0, y0 = y | 0, fx = x - x0, fy = y - y0;
      const i00 = (y0 * sw + x0) * 4, i10 = i00 + 4, i01 = i00 + sw * 4, i11 = i01 + 4;
      const w00 = (1 - fx) * (1 - fy), w10 = fx * (1 - fy), w01 = (1 - fx) * fy, w11 = fx * fy;
      sortie[o] = src[i00] * w00 + src[i10] * w10 + src[i01] * w01 + src[i11] * w11;
      sortie[o + 1] = src[i00 + 1] * w00 + src[i10 + 1] * w10 + src[i01 + 1] * w01 + src[i11 + 1] * w11;
      sortie[o + 2] = src[i00 + 2] * w00 + src[i10 + 2] * w10 + src[i01 + 2] * w01 + src[i11 + 2] * w11;
      sortie[o + 3] = 255;
    }
  }
  return { data: sortie, width: largeur, height: hauteur };
}

export function tourner90(img, sensHoraire = true) {
  const { width: w, height: h, data } = img;
  const sortie = new Uint8ClampedArray(w * h * 4);
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const nx = sensHoraire ? h - 1 - y : y;
      const ny = sensHoraire ? x : w - 1 - x;
      const s = (y * w + x) * 4, d = (ny * h + nx) * 4;
      sortie[d] = data[s]; sortie[d + 1] = data[s + 1]; sortie[d + 2] = data[s + 2]; sortie[d + 3] = 255;
    }
  }
  return { data: sortie, width: h, height: w };
}

// ---------- Nettoyage ----------

// Estimation de l'éclairage : on réduit l'image, on gomme le texte (dilatation) puis on lisse. Le rapport
// « pixel / éclairage » vaut ~1 sur le papier, quelle que soit l'ombre, et nettement moins sur l'encre.
function eclairage(gris, w, h) {
  const bloc = Math.max(4, Math.round(Math.max(w, h) / 160));
  const pw = Math.ceil(w / bloc), ph = Math.ceil(h / bloc);
  const petit = new Uint8Array(pw * ph);
  for (let py = 0; py < ph; py++) {
    for (let px = 0; px < pw; px++) {
      let somme = 0, n = 0;
      for (let y = py * bloc; y < Math.min(h, (py + 1) * bloc); y++)
        for (let x = px * bloc; x < Math.min(w, (px + 1) * bloc); x++) { somme += gris[y * w + x]; n++; }
      petit[py * pw + px] = somme / n;
    }
  }
  const dilate = new Uint8Array(pw * ph);
  const rayon = 3; // ~ la largeur d'un trait d'écriture, en blocs
  for (let py = 0; py < ph; py++) {
    for (let px = 0; px < pw; px++) {
      let m = 0;
      for (let y = Math.max(0, py - rayon); y <= Math.min(ph - 1, py + rayon); y++)
        for (let x = Math.max(0, px - rayon); x <= Math.min(pw - 1, px + rayon); x++) if (petit[y * pw + x] > m) m = petit[y * pw + x];
      dilate[py * pw + px] = m;
    }
  }
  const lisse = flouBoite(dilate, pw, ph, 2);
  return { lisse, pw, ph, bloc };
}

function valeurEclairage(e, x, y) {
  // interpolation bilinéaire dans la petite grille
  const fx = borner(x / e.bloc - 0.5, 0, e.pw - 1.001), fy = borner(y / e.bloc - 0.5, 0, e.ph - 1.001);
  const x0 = fx | 0, y0 = fy | 0, ax = fx - x0, ay = fy - y0;
  const i = y0 * e.pw + x0;
  return e.lisse[i] * (1 - ax) * (1 - ay) + e.lisse[i + 1] * ax * (1 - ay) + e.lisse[i + e.pw] * (1 - ax) * ay + e.lisse[i + e.pw + 1] * ax * ay;
}

// Modes : "couleur" (couleurs conservées, contraste rétabli), "document" (fond blanc, texte net, nuances
// de gris : le plus lisible pour un courrier ou une carte grise), "nb" (noir et blanc pur, fichier léger).
export function appliquerFiltre(img, mode) {
  const { data, width: w, height: h } = img;
  const sortie = new Uint8ClampedArray(data.length);
  const gris = niveauxDeGris(data, w, h);
  if (mode === "couleur") {
    const histo = new Uint32Array(256);
    for (let i = 0; i < gris.length; i++) histo[gris[i]]++;
    const cible = gris.length * 0.01;
    let cumul = 0, bas = 0, haut = 255;
    for (let t = 0; t < 256; t++) { cumul += histo[t]; if (cumul >= cible) { bas = t; break; } }
    cumul = 0;
    for (let t = 255; t >= 0; t--) { cumul += histo[t]; if (cumul >= cible) { haut = t; break; } }
    const ampleur = Math.max(40, haut - bas);
    for (let i = 0; i < data.length; i += 4) {
      sortie[i] = ((data[i] - bas) * 255) / ampleur;
      sortie[i + 1] = ((data[i + 1] - bas) * 255) / ampleur;
      sortie[i + 2] = ((data[i + 2] - bas) * 255) / ampleur;
      sortie[i + 3] = 255;
    }
    return { data: sortie, width: w, height: h };
  }
  const e = eclairage(gris, w, h);
  for (let y = 0, i = 0; y < h; y++) {
    for (let x = 0; x < w; x++, i++) {
      const ratio = gris[i] / Math.max(valeurEclairage(e, x, y), 1);
      let valeur;
      if (mode === "nb") {
        valeur = ratio < 0.8 ? 0 : 255;
      } else {
        const t = borner((ratio - 0.5) / 0.42, 0, 1);
        valeur = 255 * t * t * (3 - 2 * t);
      }
      const j = i * 4;
      sortie[j] = sortie[j + 1] = sortie[j + 2] = valeur;
      sortie[j + 3] = 255;
    }
  }
  return { data: sortie, width: w, height: h };
}

// ---------- PDF ----------

const encodeur = new TextEncoder();

// PDF minimal : une page par image JPEG, A4 (portrait ou paysage selon l'image), image ajustée sans déformation.
// Aucune dépendance : le fichier s'assemble octet par octet, avec sa table des références.
export function construirePdf(pages) {
  if (!pages.length) throw new Error("Aucune page");
  const A4 = [595.28, 841.89];
  const morceaux = [];
  let longueur = 0;
  const decalages = [];
  const ajouter = (m) => {
    const octets = typeof m === "string" ? encodeur.encode(m) : m;
    morceaux.push(octets);
    longueur += octets.length;
  };
  const objet = (numero, corps) => {
    decalages[numero] = longueur;
    ajouter(`${numero} 0 obj\n`);
    ajouter(corps);
    ajouter("\nendobj\n");
  };
  ajouter(new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x34, 0x0a, 0x25, 0xe2, 0xe3, 0xcf, 0xd3, 0x0a])); // %PDF-1.4 + commentaire binaire
  const nbObjets = 2 + pages.length * 3;
  objet(1, "<< /Type /Catalog /Pages 2 0 R >>");
  objet(2, `<< /Type /Pages /Count ${pages.length} /Kids [${pages.map((_, i) => `${3 + i * 3} 0 R`).join(" ")}] >>`);
  pages.forEach((p, i) => {
    const paysage = p.largeur > p.hauteur;
    const [pl, ph] = paysage ? [A4[1], A4[0]] : A4;
    const echelle = Math.min(pl / p.largeur, ph / p.hauteur);
    const l = p.largeur * echelle, hh = p.hauteur * echelle;
    const x = (pl - l) / 2, y = (ph - hh) / 2;
    const contenu = `q ${l.toFixed(2)} 0 0 ${hh.toFixed(2)} ${x.toFixed(2)} ${y.toFixed(2)} cm /Im0 Do Q`;
    const n = 3 + i * 3;
    objet(n, `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${pl.toFixed(2)} ${ph.toFixed(2)}] /Resources << /XObject << /Im0 ${n + 2} 0 R >> >> /Contents ${n + 1} 0 R >>`);
    objet(n + 1, `<< /Length ${contenu.length} >>\nstream\n${contenu}\nendstream`);
    decalages[n + 2] = longueur;
    ajouter(`${n + 2} 0 obj\n<< /Type /XObject /Subtype /Image /Width ${p.largeur} /Height ${p.hauteur} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${p.jpeg.length} >>\nstream\n`);
    ajouter(p.jpeg);
    ajouter("\nendstream\nendobj\n");
  });
  const debutXref = longueur;
  let xref = `xref\n0 ${nbObjets + 1}\n0000000000 65535 f \n`;
  for (let n = 1; n <= nbObjets; n++) xref += `${String(decalages[n]).padStart(10, "0")} 00000 n \n`;
  ajouter(xref);
  ajouter(`trailer\n<< /Size ${nbObjets + 1} /Root 1 0 R >>\nstartxref\n${debutXref}\n%%EOF\n`);
  const pdf = new Uint8Array(longueur);
  let pos = 0;
  for (const m of morceaux) { pdf.set(m, pos); pos += m.length; }
  return pdf;
}
