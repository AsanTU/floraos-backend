"""Pilot hardening 4: REGISTRATION_ENABLED switch and startup warnings."""
import logging

import pytest
from fastapi.testclient import TestClient

from app.config import MIN_SECRET_KEY_LENGTH, Settings, get_settings
from app.main import app, startup_warnings
from scripts import create_shop as cli
from tests.test_flow import API

BODY = {"shop_name": "New Shop", "full_name": "New Owner", "email": "new@x.kg", "password": "password123"}


def settings(**kw) -> Settings:
    return Settings(_env_file=None, secret_key=kw.pop("secret_key", "k" * 40), **kw)


def test_setting_defaults_to_enabled_and_parses_env(monkeypatch):
    assert settings().registration_enabled is True
    monkeypatch.setenv("REGISTRATION_ENABLED", "false")
    assert Settings(_env_file=None, secret_key="k" * 40).registration_enabled is False
    monkeypatch.setenv("REGISTRATION_ENABLED", "true")
    assert Settings(_env_file=None, secret_key="k" * 40).registration_enabled is True


def test_register_works_when_enabled(client):
    assert get_settings().registration_enabled is True  # the test/dev/demo default
    r = client.post(f"{API}/auth/register", json=BODY)
    assert r.status_code == 201 and r.json()["user"]["role"] == "owner"


def test_register_is_403_when_disabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    r = client.post(f"{API}/auth/register", json=BODY)
    assert r.status_code == 403
    assert "Registration is disabled" in r.json()["detail"]
    # nothing was created: the same email can not log in, and re-enabling lets it register
    assert client.post(f"{API}/auth/login", json={"email": BODY["email"], "password": BODY["password"]}).status_code == 401
    monkeypatch.setattr(get_settings(), "registration_enabled", True)
    assert client.post(f"{API}/auth/register", json=BODY).status_code == 201


def test_disabled_answers_403_even_for_invalid_payload_and_leaks_nothing(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    for payload in ({}, {**BODY, "email": "nope"}, {**BODY, "password": "x"}):
        r = client.post(f"{API}/auth/register", json=payload)
        assert r.status_code == 403
    taken = client.post(f"{API}/auth/register", json=BODY)  # no 409 'email exists' oracle either
    assert taken.status_code == 403


def test_login_and_staff_creation_unaffected_when_disabled(client, owner, monkeypatch):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    assert client.post(f"{API}/auth/login", json={"email": "owner@a.kg", "password": "password123"}).status_code == 200
    r = client.post(f"{API}/staff", headers=owner, json={"email": "f@a.kg", "full_name": "Flo", "password": "password123", "role": "florist"})
    assert r.status_code == 201


def test_create_shop_works_when_registration_is_closed(client, monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    monkeypatch.setenv(cli.PASSWORD_ENV, "password123")
    assert cli.main(["--shop-name", "Pilot Roses", "--owner-name", "Aigul Owner", "--email", "aigul@pilot.kg"]) == 0
    assert client.post(f"{API}/auth/login", json={"email": "aigul@pilot.kg", "password": "password123"}).status_code == 200


# ---- startup warnings ----
@pytest.fixture(autouse=True)
def _logger_enabled():
    # conftest runs `alembic upgrade`, whose env.py calls logging.config.fileConfig(), which disables
    # loggers that already exist (like "floraos"); a real server process never does that.
    logging.getLogger("floraos").disabled = False


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == "floraos"]


def test_warns_when_registration_enabled(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=True))
    msgs = warnings_of(caplog)
    assert len(msgs) == 1 and "registration is ENABLED" in msgs[0] and "REGISTRATION_ENABLED=false" in msgs[0]


def test_no_warning_when_registration_disabled_and_key_long(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=False))
    assert warnings_of(caplog) == []


@pytest.mark.parametrize("length,warns", [(MIN_SECRET_KEY_LENGTH - 1, True), (MIN_SECRET_KEY_LENGTH, False), (5, True)])
def test_warns_on_short_secret_key_without_leaking_it(caplog, length, warns):
    secret = "s3cr3t" * 10
    secret = secret[:length]
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=False, secret_key=secret))
    msgs = warnings_of(caplog)
    assert bool(msgs) is warns
    assert all(secret not in m for m in msgs)
    if warns:
        assert "SECRET_KEY" in msgs[0] and "32" in msgs[0]


def test_both_warnings_and_warning_only(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        startup_warnings(settings(registration_enabled=True, secret_key="short"))  # must not raise
    assert len(warnings_of(caplog)) == 2


def test_warnings_are_emitted_at_real_app_startup(caplog):
    with caplog.at_level(logging.WARNING, logger="floraos"):
        with TestClient(app):  # runs the lifespan
            pass
    assert any("registration is ENABLED" in m for m in warnings_of(caplog))  # test env keeps the default (on)
