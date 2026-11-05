"""Pre-deploy hardening (release-readiness review 2026-11-05, items D1-D6).

D3  SQL parameters must not reach the logs      D6  a settings error must not echo DATABASE_URL
D2  placeholder SECRET_KEY warns at startup     D4  uvicorn must not trust X-Forwarded-For on its own
D1  documented: scripts/alembic need SECRET_KEY
"""
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import PLACEHOLDER_SECRET_KEYS, Settings, is_placeholder_secret
from app.db import engine, get_db
from app.main import app, create_app, startup_warnings
from tests.test_flow import API

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _floraos_logger_enabled():
    # alembic's fileConfig() (run by the schema fixture) disables loggers that already exist
    logging.getLogger("floraos").disabled = False


def settings(**kw) -> Settings:
    return Settings(_env_file=None, secret_key=kw.pop("secret_key", "k" * 40), **kw)


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == "floraos"]


# ---------------------------------------------------------------- D3: SQL parameters in logs
PHONE = "+996555123456"
EMAIL = "secret.person@leak-check.example"


def _failing_app():
    application = create_app()

    @application.get("/boom")
    def boom(db: Session = Depends(get_db)):
        # a real statement with bound parameters that fails in the database (unknown column)
        db.execute(text("INSERT INTO shops (name, no_such_column) VALUES (:n, :p)"), {"n": EMAIL, "p": PHONE})

    return application


def test_engine_hides_parameters():
    assert engine.hide_parameters is True


def test_unhandled_db_error_log_has_no_sql_parameters(caplog):
    client = TestClient(_failing_app(), raise_server_exceptions=False)
    with caplog.at_level(logging.DEBUG):
        r = client.get("/boom")
    assert r.status_code == 500 and r.json() == {"detail": "Internal server error"}
    logged = caplog.text
    # the control: the failure really was logged, with the SQL and the driver error ...
    assert "Unhandled error" in logged and "no_such_column" in logged and "ProgrammingError" in logged
    # ... but none of the bound values is anywhere in the logged text (message, traceback, SQL)
    assert PHONE not in logged and EMAIL not in logged and "[parameters:" not in logged
    assert PHONE not in r.text and EMAIL not in r.text


# ---------------------------------------------------------------- D6: settings error hides DATABASE_URL
DB_URL_SENTINEL = "postgresql://sentineluser:SentinelPassw0rd@sentinel-host.example:5432/sentinel_db"


def _assert_no_url_fragments(msg: str):
    for fragment in ("sentinel", "Sentinel", "postgresql://", "5432"):
        assert fragment not in msg, f"settings error leaks part of DATABASE_URL: {fragment!r}"


def test_missing_secret_key_error_does_not_echo_database_url(monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", DB_URL_SENTINEL)
    with pytest.raises(ValidationError) as ei:
        Settings(_env_file=None)
    msg = str(ei.value)
    assert "secret_key" in msg and "Field required" in msg  # still tells which field is missing
    _assert_no_url_fragments(msg)
    assert "input_value" not in msg


def test_missing_secret_key_at_process_start_prints_no_database_url(tmp_path):
    """The real failure path: importing the app without SECRET_KEY (cwd has no .env)."""
    env = {k: v for k, v in os.environ.items() if k not in ("SECRET_KEY", "DATABASE_URL")}
    env.update(DATABASE_URL=DB_URL_SENTINEL, PYTHONPATH=str(ROOT))
    p = subprocess.run([sys.executable, "-c", "import app.main"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    out = p.stdout + p.stderr
    assert p.returncode != 0 and "secret_key" in out
    _assert_no_url_fragments(out)


# ---------------------------------------------------------------- D2: placeholder SECRET_KEY
def example_secret() -> str:
    m = re.search(r"^SECRET_KEY=(.*)$", (ROOT / ".env.example").read_text(), re.M)
    assert m, ".env.example has no SECRET_KEY line"
    return m.group(1).strip()


@pytest.mark.parametrize("value", [
    "change-me-generate-with-openssl-rand-hex-32",  # the old .env.example value
    "CHANGE-ME", "Change-Me-Please-" + "x" * 30, "x" * 20 + "generate-with" + "y" * 20, "  GENERATE-WITH-openssl  ",
])
def test_placeholder_detection(value):
    assert is_placeholder_secret(value)


@pytest.mark.parametrize("value", ["k" * 40, "a3f9" * 16, "s3cr3t" * 10, "test-secret-key-not-for-production-0123456789"])
def test_real_looking_keys_are_not_placeholders(value):
    assert not is_placeholder_secret(value)


def test_env_example_secret_is_a_detected_placeholder():
    value = example_secret()
    assert is_placeholder_secret(value)
    assert value.lower() in PLACEHOLDER_SECRET_KEYS or "change-me" in value.lower()


def test_placeholder_secret_warns_without_leaking_it(caplog):
    for secret in (example_secret(), "change-me-generate-with-openssl-rand-hex-32", "Please-CHANGE-ME-" + "z" * 30):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="floraos"):
            startup_warnings(settings(registration_enabled=False, secret_key=secret))  # must not raise
        msgs = warnings_of(caplog)
        assert any("placeholder" in m and "SECRET_KEY" in m for m in msgs)
        assert all(secret not in m and secret.lower() not in m.lower() for m in msgs)
        assert all(secret not in r.getMessage() for r in caplog.records)


def test_long_placeholder_gives_exactly_one_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=False, secret_key="change-me-" + "x" * 40))
    assert len(warnings_of(caplog)) == 1


def test_short_placeholder_gives_both_secret_warnings(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=False, secret_key="CHANGE-ME"))
    msgs = warnings_of(caplog)
    assert len(msgs) == 2 and any("shorter than" in m for m in msgs) and any("placeholder" in m for m in msgs)


def test_real_key_gives_no_placeholder_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=False, secret_key="a3f9" * 16))
    assert warnings_of(caplog) == []


def test_placeholder_warning_is_emitted_at_real_app_startup(caplog, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings(registration_enabled=False, secret_key=example_secret()))
    with caplog.at_level(logging.WARNING, logger="floraos"):
        with TestClient(app):  # runs the lifespan
            pass
    assert any("placeholder" in m for m in warnings_of(caplog))


# ---------------------------------------------------------------- D4: X-Forwarded-For vs uvicorn
def _serve(**config):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off", ws="none", **config))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert srv.started, "uvicorn did not start"
    return srv, t, port


def _spoof_outcome(**config) -> list[int]:
    """Five failed logins for different emails from 127.0.0.1 (per-IP limit 5), then one more with a spoofed
    X-Forwarded-For. Returns the status codes of the last two requests (no header, spoofed header)."""
    srv, t, port = _serve(**config)
    try:
        url = f"http://127.0.0.1:{port}{API}/auth/login"
        codes = []
        for i in range(5):
            codes.append(httpx.post(url, json={"email": f"a{i}@probe.example", "password": "wrong-password"}).status_code)
        assert codes == [401] * 5
        plain = httpx.post(url, json={"email": "a5@probe.example", "password": "wrong-password"}).status_code
        spoofed = httpx.post(url, json={"email": "b0@probe.example", "password": "wrong-password"},
                             headers={"X-Forwarded-For": "203.0.113.9"}).status_code
        return [plain, spoofed]
    finally:
        srv.should_exit = True
        t.join(10)


def test_uvicorn_default_lets_a_spoofed_header_bypass_the_ip_limit():
    """Documents WHY the flag is needed: uvicorn's own default trusts 127.0.0.1 and rewrites the client address."""
    assert _spoof_outcome() == [429, 401]  # blocked without the header, bypassed with it


def test_no_proxy_headers_keeps_the_ip_limit_against_a_spoofed_header():
    assert _spoof_outcome(proxy_headers=False) == [429, 429]


def test_start_command_uses_no_proxy_headers():
    cmd = re.search(r"^\s*startCommand:\s*(.+)$", (ROOT / "render.yaml").read_text(), re.M)
    assert cmd, "render.yaml has no startCommand"
    assert "--no-proxy-headers" in cmd.group(1) and "uvicorn app.main:app" in cmd.group(1)


def test_readme_documents_no_proxy_headers_and_secret_key_for_scripts():
    readme = (ROOT / "README.md").read_text()
    assert "--no-proxy-headers" in readme
    # D1: alembic and the scripts import the settings, so they need SECRET_KEY too (even for --help)
    assert "they need `SECRET_KEY`" in readme and "even for `--help`" in readme
