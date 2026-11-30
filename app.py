"""Banger Songs Player – Startpunkt.

    python app.py

Startet die Desktop-Oberfläche; diese startet die Audio-Engine (Discord-Bot)
automatisch als eigenen Hintergrundprozess.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fatal(message: str) -> None:
    print(message, file=sys.stderr)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "Banger Songs Player", 0x10)
        except Exception:
            pass


def main() -> int:
    if sys.version_info < (3, 10):
        _fatal("Python 3.10 oder neuer wird benötigt.")
        return 1
    try:
        from src.ui.app import run
    except ImportError as exc:
        _fatal(f"Fehlende Abhängigkeit: {exc}\n\nBitte zuerst scripts\\setup.ps1 ausführen "
               "(installiert alle Pakete in .venv).")
        return 1
    return run()


if __name__ == "__main__":
    sys.exit(main())
