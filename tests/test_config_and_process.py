import logging
import os

import pytest

from src.config import secrets
from src.config.settings import load_dotenv

FAKE_TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GaBcDe.abcdefghijklmnopqrstuvwxyz0123456789AB"


def test_redaction_masks_tokens(caplog):
    assert "***" in secrets.redact(f"token={FAKE_TOKEN}")
    assert FAKE_TOKEN not in secrets.redact(f"x {FAKE_TOKEN} y")
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "Login mit %s", (FAKE_TOKEN,), None)
    secrets.RedactingFilter().filter(rec)
    assert FAKE_TOKEN not in rec.getMessage()


def test_token_shape_check():
    assert secrets.looks_like_token(FAKE_TOKEN)
    assert not secrets.looks_like_token("hallo")


def test_invite_client_id_from_token():
    pytest.importorskip("PySide6")
    from src.ui.dialogs import client_id_from_token, invite_url
    assert client_id_from_token(FAKE_TOKEN) == "123456789012345678"
    assert "permissions=36701184" in invite_url("1")


def test_dotenv_parser(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# Kommentar\nBSP_TEST_A=1\nexport BSP_TEST_B="mit leer"\nKAPUTT\n', encoding="utf-8")
    monkeypatch.delenv("BSP_TEST_A", raising=False)
    monkeypatch.delenv("BSP_TEST_B", raising=False)
    load_dotenv(env)
    assert os.environ["BSP_TEST_A"] == "1" and os.environ["BSP_TEST_B"] == "mit leer"
