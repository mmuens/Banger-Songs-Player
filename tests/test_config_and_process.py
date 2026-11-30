import json
import logging
import os
import socket
import subprocess
import sys
import time

import pytest

from src.application import protocol
from src.config import secrets
from src.config.settings import PROJECT_ROOT, load_dotenv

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


def test_engine_process_starts_and_answers(tmp_path):
    """Startet die echte Engine als Prozess (wie die Oberfläche es tut)."""
    env = dict(os.environ, BSP_IPC_SECRET="testgeheimnis", BSP_DATA_DIR=str(tmp_path), PYTHONUNBUFFERED="1")
    env.pop("DISCORD_BOT_TOKEN", None)
    proc = subprocess.Popen([sys.executable, "-u", "-m", "src.engine"], cwd=PROJECT_ROOT, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        line = proc.stdout.readline().decode().strip()
        try:
            import discord  # noqa: F401
        except ImportError:
            assert line.startswith("BSP_ENGINE_ERROR")
            assert proc.wait(10) == 3
            return
        assert line.startswith(protocol.READY_PREFIX), line
        port = int(line.split()[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            f = s.makefile("rwb")
            f.write(protocol.encode({"type": "hello", "secret": "testgeheimnis"}))
            f.flush()
            assert json.loads(f.readline())["type"] == "hello_ok"
            f.write(protocol.encode(protocol.request(1, "get_status")))
            f.flush()
            resp = json.loads(f.readline())
            while resp.get("type") != "response":
                resp = json.loads(f.readline())
            assert resp["ok"] and resp["result"]["bot"]["state"] == "offline"
            f.write(protocol.encode(protocol.request(2, "connect")))
            f.flush()
            resp = json.loads(f.readline())
            while resp.get("type") != "response":
                resp = json.loads(f.readline())
            assert resp["error"]["code"] == "no_token"
        # Elternprozess "stirbt": stdin schließen -> Engine beendet sich selbst
        proc.stdin.close()
        t0 = time.time()
        assert proc.wait(15) == 0
        assert time.time() - t0 < 15
    finally:
        if proc.poll() is None:
            proc.kill()
