"""Pilot hardening 5: failed-login throttling. Time is a fake clock: nothing here sleeps."""
import pytest

from app.config import Settings, get_settings
from app.ratelimit import FailureLimiter, LoginLimiter, get_login_limiter, set_login_limiter
from tests.test_flow import API

PW = "password123"
GENERIC = {"detail": "Invalid email or password"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


def use_limiter(clock, per_email=5, per_ip=100, window=900):
    set_login_limiter(LoginLimiter(per_email, per_ip, window, clock))


def attempt(client, email="owner@a.kg", password=PW, headers=None):
    return client.post(f"{API}/auth/login", json={"email": email, "password": password}, headers=headers or {})


# ---------- unit: FailureLimiter ----------
def test_unit_blocks_at_max_and_unblocks_exactly_when_window_passes(clock):
    lim = FailureLimiter(3, 900, clock)
    for _ in range(2):
        lim.record_failure("k")
        clock.advance(10)
    assert lim.retry_after("k") == 0
    lim.record_failure("k")                      # third failure at t=20
    assert lim.retry_after("k") == 880           # oldest failure (t=0) expires at 900
    clock.advance(879)
    assert lim.retry_after("k") == 1
    clock.advance(1)                             # t=900: the first failure left the window
    assert lim.retry_after("k") == 0


def test_unit_window_slides_and_reset_and_isolation(clock):
    lim = FailureLimiter(2, 100, clock)
    lim.record_failure("a")
    clock.advance(60)
    lim.record_failure("a")
    assert lim.retry_after("a") == 40
    assert lim.retry_after("b") == 0
    lim.reset("a")
    assert lim.retry_after("a") == 0
    lim.record_failure("a")
    clock.advance(101)                           # old failures age out
    lim.record_failure("a")
    assert lim.retry_after("a") == 0


def test_unit_memory_is_bounded(clock, monkeypatch):
    import app.ratelimit as rl

    monkeypatch.setattr(rl, "MAX_TRACKED_KEYS", 10)
    lim = FailureLimiter(5, 100, clock)
    for i in range(25):
        lim.record_failure(f"k{i}")
    assert len(lim._failures) <= 10
    clock.advance(1000)
    lim.record_failure("fresh")
    assert len(lim._failures) == 1               # expired keys are swept, not kept forever


# ---------- API: per email ----------
def test_fifth_failure_ok_sixth_attempt_429_with_retry_after(client, owner, clock):
    use_limiter(clock)
    for _ in range(5):
        r = attempt(client, password="wrong-password")
        assert r.status_code == 401 and r.json() == GENERIC
    r = attempt(client, password="wrong-password")
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "900"
    assert r.json() == {"detail": "Too many failed login attempts. Try again later."}
    assert "Invalid" not in r.text


def test_correct_password_is_also_refused_while_blocked_then_works_after_window(client, owner, clock):
    use_limiter(clock)
    for _ in range(5):
        attempt(client, password="wrong-password")
    assert attempt(client).status_code == 429          # the right password must not reveal itself
    clock.advance(100)
    r = attempt(client)
    assert r.status_code == 429 and r.headers["Retry-After"] == "800"
    clock.advance(799)
    r = attempt(client)
    assert r.status_code == 429 and r.headers["Retry-After"] == "1"
    clock.advance(1)
    assert attempt(client).status_code == 200


def test_blocked_attempts_do_not_extend_the_block(client, owner, clock):
    use_limiter(clock)
    for _ in range(5):
        attempt(client, password="wrong-password")
    for _ in range(21):                                # hammers every 40 s until t=1840, still blocked
        clock.advance(40)
        assert attempt(client, password="wrong-password").status_code == 429
    clock.advance(60)                                  # t=1900: 900 s after the 5th failure
    assert attempt(client).status_code == 200          # the hammering did not push the unblock time back


def test_success_resets_the_email_counter(client, owner, clock):
    use_limiter(clock)
    for _ in range(4):
        attempt(client, password="wrong-password")
    assert attempt(client).status_code == 200
    for _ in range(4):                                  # 8 failures in total, but never 5 in a row
        assert attempt(client, password="wrong-password").status_code == 401
    assert attempt(client).status_code == 200


def test_unknown_email_and_wrong_password_look_identical_and_both_throttle(client, owner, clock):
    use_limiter(clock)
    known = attempt(client, password="wrong-password")
    unknown = attempt(client, email="nobody@a.kg", password="wrong-password")
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json()) == (401, GENERIC)
    for _ in range(4):
        attempt(client, email="nobody@a.kg", password="wrong-password")
    ghost = attempt(client, email="nobody@a.kg", password="wrong-password")
    for _ in range(4):
        attempt(client, password="wrong-password")
    real = attempt(client, password="wrong-password")
    assert ghost.status_code == real.status_code == 429
    assert ghost.json() == real.json() and ghost.headers["Retry-After"] == real.headers["Retry-After"]


def test_deactivated_user_is_generic_401_and_counted(client, owner, clock):
    from tests.conftest import make_staff

    use_limiter(clock, per_email=2)
    _, sid = make_staff(client, owner, "florist", "f@a.kg")
    assert client.patch(f"{API}/staff/{sid}", headers=owner, json={"is_active": False}).status_code == 200
    for _ in range(2):
        r = attempt(client, email="f@a.kg")
        assert r.status_code == 401 and r.json() == GENERIC
    assert attempt(client, email="f@a.kg").status_code == 429


def test_email_is_case_insensitive_and_isolated_from_other_emails(client, owner, clock):
    use_limiter(clock, per_email=3)
    for e in ("OWNER@a.kg", "Owner@A.kg", "owner@a.kg"):
        assert attempt(client, email=e, password="wrong-password").status_code == 401
    assert attempt(client, email="oWNer@a.kg").status_code == 429
    other = client.post(f"{API}/auth/register", json={"shop_name": "B Shop", "full_name": "B Owner", "email": "b@b.kg", "password": PW})
    assert other.status_code == 201
    assert attempt(client, email="b@b.kg").status_code == 200   # a different account is not locked out


# ---------- API: per IP ----------
def test_per_ip_limit_spans_different_emails(client, owner, clock):
    use_limiter(clock, per_email=100, per_ip=5)
    for i in range(5):
        assert attempt(client, email=f"user{i}@a.kg", password="wrong-password").status_code == 401
    r = attempt(client, email="user99@a.kg", password="wrong-password")
    assert r.status_code == 429 and r.headers["Retry-After"] == "900"
    assert attempt(client).status_code == 429          # even a valid login from this IP
    clock.advance(900)
    assert attempt(client).status_code == 200


def test_success_does_not_reset_the_ip_counter(client, owner, clock):
    """Documented: an attacker holding one valid account must not be able to reset the IP counter."""
    use_limiter(clock, per_email=100, per_ip=5)
    for i in range(4):
        attempt(client, email=f"user{i}@a.kg", password="wrong-password")
    assert attempt(client).status_code == 200
    assert attempt(client, email="user9@a.kg", password="wrong-password").status_code == 401  # 5th failure
    assert attempt(client).status_code == 429


def test_x_forwarded_for_is_ignored_by_default(client, owner, clock):
    assert get_settings().trust_forwarded_for is False
    use_limiter(clock, per_email=100, per_ip=5)
    for i in range(5):  # a spoofing client rotates the header to look like a new address each time
        assert attempt(client, password="wrong-password", headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code == 401
    r = attempt(client, password="wrong-password", headers={"X-Forwarded-For": "10.9.9.9"})
    assert r.status_code == 429


def test_x_forwarded_for_used_only_when_enabled_and_only_its_last_entry(client, owner, clock, monkeypatch):
    monkeypatch.setattr(get_settings(), "trust_forwarded_for", True)
    use_limiter(clock, per_email=100, per_ip=3)
    for i in range(3):  # client-supplied first entries differ, our proxy's (last) entry is the same: same client
        r = attempt(client, password="wrong-password", headers={"X-Forwarded-For": f"66.6.6.{i}, 203.0.113.7"})
        assert r.status_code == 401
    assert attempt(client, password="wrong-password", headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.7"}).status_code == 429
    # a different real client (different last entry) is unaffected
    assert attempt(client, headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.8"}).status_code == 200
    # garbage in the header falls back to the socket peer instead of crashing or becoming a key
    assert attempt(client, headers={"X-Forwarded-For": "not-an-ip"}).status_code == 200


# ---------- settings ----------
def test_limits_come_from_settings(client, owner, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_max_failures_per_email", 2)
    monkeypatch.setattr(get_settings(), "login_max_failures_per_ip", 50)
    monkeypatch.setattr(get_settings(), "login_window_seconds", 60)
    set_login_limiter(None)                             # rebuilt from settings on next use
    limiter = get_login_limiter()
    assert (limiter.by_email.max_failures, limiter.by_ip.max_failures, limiter.by_email.window) == (2, 50, 60)
    assert attempt(client, password="wrong-password").status_code == 401
    assert attempt(client, password="wrong-password").status_code == 401
    r = attempt(client, password="wrong-password")
    assert r.status_code == 429 and r.headers["Retry-After"] == "60"


def test_setting_defaults_and_env_names(monkeypatch):
    s = Settings(_env_file=None, secret_key="k" * 40)
    assert (s.login_max_failures_per_email, s.login_max_failures_per_ip, s.login_window_seconds, s.trust_forwarded_for) == (5, 5, 900, False)
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_EMAIL", "7")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_IP", "9")
    monkeypatch.setenv("LOGIN_WINDOW_SECONDS", "120")
    monkeypatch.setenv("TRUST_FORWARDED_FOR", "true")
    s = Settings(_env_file=None, secret_key="k" * 40)
    assert (s.login_max_failures_per_email, s.login_max_failures_per_ip, s.login_window_seconds, s.trust_forwarded_for) == (7, 9, 120, True)


def test_other_endpoints_are_not_throttled(client, owner, clock):
    use_limiter(clock, per_email=2, per_ip=2)
    for _ in range(3):
        attempt(client, password="wrong-password")
    assert attempt(client).status_code == 429
    assert client.get(f"{API}/auth/me", headers=owner).status_code == 200      # a valid JWT keeps working
    assert client.post(f"{API}/auth/register", json={"shop_name": "C Shop", "full_name": "C Owner", "email": "c@c.kg", "password": PW}).status_code == 201
