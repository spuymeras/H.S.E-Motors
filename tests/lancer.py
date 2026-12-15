"""Lance tous les tests du projet, un par un, chacun dans son propre processus avec une base jetable.

    python3 tests/lancer.py              # tous les tests
    python3 tests/lancer.py suivi        # seulement ceux dont le nom contient « suivi »

Chaque test crée sa propre base dans un dossier temporaire supprimé ensuite : la vraie base n'est
jamais touchée. Code de sortie 0 si tout passe, 1 sinon.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DOSSIER = Path(__file__).resolve().parent


def main(filtres):
    fichiers = sorted(p for p in DOSSIER.glob("test_*.py") if not filtres or any(f in p.name for f in filtres))
    if not fichiers:
        print("Aucun test trouvé.")
        return 1
    echecs = []
    total_verifs = 0
    for fichier in fichiers:
        tmp = tempfile.mkdtemp(prefix="hse_tests_")
        debut = time.time()
        try:
            resultat = subprocess.run(
                [sys.executable, str(fichier)], cwd=str(DOSSIER.parent), capture_output=True, text=True,
                env={**os.environ, "TMPDIR": tmp, "PYTHONWARNINGS": "ignore"}, timeout=600,
            )
            sortie = resultat.stdout + resultat.stderr
            ok = resultat.returncode == 0
        except subprocess.TimeoutExpired:
            sortie, ok = "Délai dépassé (10 min)", False
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        m = re.search(r"(\d+) vérifications", sortie)
        verifs = int(m.group(1)) if m else 0
        total_verifs += verifs
        print(f"{'OK    ' if ok else 'ÉCHEC '} {fichier.name:<32} {verifs:>4} vérifications  ({time.time() - debut:.1f}s)")
        if not ok:
            echecs.append(fichier.name)
            print("\n".join("    " + ligne for ligne in sortie.strip().splitlines()[-25:]))
    print(f"\n{len(fichiers) - len(echecs)}/{len(fichiers)} fichiers de test réussis, {total_verifs} vérifications.")
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
