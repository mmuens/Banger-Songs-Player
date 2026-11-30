from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

from .secrets import RedactingFilter


def setup_logging(log_dir: Path, name: str, level: int = logging.INFO, console: bool = True) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    redact = RedactingFilter()
    fh = logging.handlers.RotatingFileHandler(
        log_dir / f"{name}.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    fh.addFilter(redact)
    root.addHandler(fh)
    if console and sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        sh.addFilter(redact)
        root.addHandler(sh)
    # discord.py ist im Debug-Modus sehr gesprächig
    logging.getLogger("discord").setLevel(logging.INFO)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
