"""Start the demo again from zero: empty database, uploads and outputs, fresh demo files.

    uv run python -m scripts.reset_demo

Only files inside data/ are removed. Stop the app first (the database file is in use while it runs).
"""

import shutil

from app.config import DB_PATH, DEMO_DIR, OUTPUT_DIR, UPLOAD_DIR
from scripts.make_demo_files import make_demo_files


def reset() -> None:
    if DB_PATH.exists():
        DB_PATH.unlink()
        print(f"supprimé : {DB_PATH}")
    for folder in (UPLOAD_DIR, OUTPUT_DIR, DEMO_DIR):
        if folder.exists():
            shutil.rmtree(folder)
            print(f"vidé : {folder}")
        folder.mkdir(parents=True, exist_ok=True)
    for path in make_demo_files(DEMO_DIR):
        print(f"créé : {path}")
    print("Prêt : lancez l'application et importez data/demo/clients.csv.")


if __name__ == "__main__":
    try:
        reset()
    except PermissionError:
        print("Fichier verrouillé : arrêtez l'application (Ctrl+C) puis relancez ce script.")
        raise SystemExit(1)
