"""Render deployment readiness: DATABASE_URL normalisation, CORS, /health/ready, DOCS_ENABLED."""
import logging
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.config import Settings, normalize_database_url
from app.db import get_db
from app.main import app, create_app, startup_warnings

PW = "pa55w0rd-secret"  # placeholder, never a real credential


@pytest.fixture(autouse=True)
def _floraos_logger_enabled():
    # alembic's fileConfig() (run by the schema fixture) disables loggers that already exist
    logging.getLogger("floraos").disabled = False


def settings(**kw) -> Settings:
    return Settings(_env_file=None, secret_key=kw.pop("secret_key", "k" * 40), **kw)


# --- a) DATABASE_URL ---------------------------------------------------------------------------
@pytest.mark.parametrize("given", [
    f"postgres://u:{PW}@h.example:5432/db",
    f"postgresql://u:{PW}@h.example:5432/db",
    f"postgresql+psycopg2://u:{PW}@h.example:5432/db",
])
def test_database_url_is_normalised_to_psycopg2(given):
    assert normalize_database_url(given) == f"postgresql+psycopg2://u:{PW}@h.example:5432/db"
    assert settings(database_url=given).database_url == f"postgresql+psycopg2://u:{PW}@h.example:5432/db"


def test_database_url_other_drivers_and_options_untouched():
    assert normalize_database_url("postgresql+asyncpg://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    assert normalize_database_url("postgres://u:p@h/db?sslmode=require") == "postgresql+psycopg2://u:p@h/db?sslmode=require"
    assert normalize_database_url("  postgres://u:p@h/db ") == "postgresql+psycopg2://u:p@h/db"
    # only a leading scheme is rewritten
    assert normalize_database_url("postgresql+psycopg2://u:p@postgres://h/db").count("postgres://") == 1


def test_database_url_from_env_is_normalised(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"postgres://u:{PW}@h/db")
    assert Settings(_env_file=None, secret_key="k" * 40).database_url == f"postgresql+psycopg2://u:{PW}@h/db"


def test_database_url_never_logged_at_startup(caplog):
    with caplog.at_level(logging.DEBUG):
        startup_warnings(settings(database_url=f"postgres://u:{PW}@h/db"))
    assert PW not in caplog.text


def test_alembic_uses_normalised_setting(monkeypatch):
    """alembic/env.py must go through Settings: a Render-style postgres:// DATABASE_URL (with a % in the
    password, which configparser would otherwise reject) yields the psycopg2 URL, intact."""
    code = (
        "import os, sys, types\n"
        "from alembic import context\n"
        "from alembic.config import Config\n"
        "cfg = Config('alembic.ini')\n"
        "context.config = cfg\n"
        "import alembic.context as c\n"
        "from unittest import mock\n"
        "with mock.patch.object(c, 'is_offline_mode', return_value=True), \\\n"
        "     mock.patch.object(c, 'configure'), mock.patch.object(c, 'begin_transaction'), mock.patch.object(c, 'run_migrations'):\n"
        "    import runpy; runpy.run_path('alembic/env.py')\n"
        "print(cfg.get_main_option('sqlalchemy.url'))\n"
    )
    env = {"PATH": "/usr/bin:/bin", "DATABASE_URL": "postgres://u:p%40ss@h.example/db", "SECRET_KEY": "k" * 40}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == "postgresql+psycopg2://u:p%40ss@h.example/db"


# --- b) CORS -----------------------------------------------------------------------------------
def test_cors_default_is_not_wildcard():
    assert "*" not in settings().cors_list
    assert settings().cors_list == ["http://localhost:5173"]


def test_cors_comma_separated_list_with_spaces_and_trailing_slashes():
    s = settings(cors_origins=" https://panel.example.com/ ,https://admin.example.com,, ")
    assert s.cors_list == ["https://panel.example.com", "https://admin.example.com"]


def cors_client(origins: str) -> TestClient:
    return TestClient(create_app(settings(cors_origins=origins)))


def preflight(c: TestClient, origin: str):
    return c.options("/api/v1/orders", headers={
        "Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization",
    })


def test_cors_allows_each_listed_origin_and_rejects_others():
    c = cors_client("https://panel.example.com,https://admin.example.com")
    for o in ("https://panel.example.com", "https://admin.example.com"):
        r = preflight(c, o)
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == o
    r = preflight(c, "https://evil.example.com")
    assert r.status_code == 400 and "access-control-allow-origin" not in r.headers
    # the browser sends no trailing slash: a configured trailing slash must still match
    assert preflight(cors_client("https://panel.example.com/"), "https://panel.example.com").status_code == 200


def test_cors_default_app_does_not_echo_foreign_origin():
    r = TestClient(app).get("/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r.headers


def test_wildcard_cors_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(cors_origins="*", registration_enabled=False))
    assert any("CORS_ORIGINS contains '*'" in r.getMessage() for r in caplog.records)


# --- c) /health/ready ---------------------------------------------------------------------------
def test_health_is_unchanged_and_constant(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_health_ready_ok_with_database(client):
    r = client.get("/health/ready")
    assert r.status_code == 200 and r.json() == {"status": "ok", "database": "ok"}


def test_health_ready_503_when_database_fails_and_health_stays_up(client, caplog):
    class BrokenSession:
        def execute(self, *a, **k):
            raise OperationalError("SELECT 1", {}, Exception(f"could not connect to postgres://u:{PW}@h/db"))

        def scalar(self, *a, **k):
            raise AssertionError("not expected")

    def broken():
        yield BrokenSession()

    app.dependency_overrides[get_db] = broken
    try:
        with caplog.at_level(logging.ERROR, logger="floraos"):
            r = client.get("/health/ready")
            live = client.get("/health")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert r.status_code == 503 and r.json() == {"status": "unavailable", "database": "error"}
    assert PW not in r.text and PW not in caplog.text and "OperationalError" in caplog.text
    assert live.status_code == 200 and live.json() == {"status": "ok"}


def test_health_ready_needs_no_credentials(client):
    assert client.get("/health/ready", headers={"Authorization": "Bearer junk"}).status_code == 200


# --- d) DOCS_ENABLED ---------------------------------------------------------------------------
def test_docs_default_enabled_for_dev():
    assert settings().docs_enabled is True
    c = TestClient(create_app(settings()))
    assert c.get("/docs").status_code == 200
    assert c.get("/openapi.json").status_code == 200


def test_docs_disabled_hides_docs_redoc_and_openapi_but_not_the_api(monkeypatch):
    monkeypatch.setenv("DOCS_ENABLED", "false")
    s = Settings(_env_file=None, secret_key="k" * 40)
    assert s.docs_enabled is False
    c = TestClient(create_app(s))
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert c.get(path).status_code == 404, path
    assert c.get("/health").status_code == 200
    assert c.get("/api/v1/orders").status_code == 401  # routes are still there, still protected
