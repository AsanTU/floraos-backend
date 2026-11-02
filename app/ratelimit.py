"""Failed-login throttling.

LIMITATIONS (by design, acceptable for a single-process pilot):
  * state lives in this process's memory: it is lost on restart and NOT shared between workers
    or hosts, so with N workers an attacker effectively gets N times the limit;
  * behind a reverse proxy every client shares the proxy's address unless TRUST_FORWARDED_FOR is
    enabled (and only enable it behind exactly one proxy you control);
  * a reverse-proxy/WAF limit or a shared store (Redis) is the real fix for multi-worker setups.

Counting: every failed login (wrong password, unknown email, inactive user) records one failure
against the normalised email AND the client IP. While either key has reached its maximum within
the window, login answers 429 + Retry-After without even checking the password. A successful login
clears the email's counter; the IP counter is only cleared by time (otherwise an attacker holding
one valid account could reset it between guesses against other accounts).
"""
from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import Request

from app.config import get_settings

MAX_TRACKED_KEYS = 50_000


class FailureLimiter:
    def __init__(self, max_failures: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.max_failures = max_failures
        self.window = window_seconds
        self.clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _live(self, key: str, now: float) -> deque[float] | None:
        q = self._failures.get(key)
        if q is None:
            return None
        while q and q[0] <= now - self.window:
            q.popleft()
        if not q:
            del self._failures[key]
            return None
        return q

    def retry_after(self, key: str) -> int:
        """Seconds until `key` may try again; 0 if it is not blocked."""
        with self._lock:
            now = self.clock()
            q = self._live(key, now)
            if q is None or len(q) < self.max_failures:
                return 0
            # blocked until enough old failures expire to get back under the maximum
            expires = q[len(q) - self.max_failures] + self.window
            return max(1, math.ceil(expires - now))

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = self.clock()
            q = self._live(key, now)
            if q is None:
                if len(self._failures) >= MAX_TRACKED_KEYS:
                    self._sweep(now)
                    while len(self._failures) >= MAX_TRACKED_KEYS:  # still full: drop the oldest key
                        self._failures.pop(next(iter(self._failures)))
                q = self._failures.setdefault(key, deque())
            q.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _sweep(self, now: float) -> None:
        for k in list(self._failures):
            self._live(k, now)


class LoginLimiter:
    """Two independent counters (email, IP) behind one small interface."""

    def __init__(self, per_email: int, per_ip: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.by_email = FailureLimiter(per_email, window_seconds, clock)
        self.by_ip = FailureLimiter(per_ip, window_seconds, clock)

    def retry_after(self, email: str, ip: str) -> int:
        return max(self.by_email.retry_after(email), self.by_ip.retry_after(ip))

    def record_failure(self, email: str, ip: str) -> None:
        self.by_email.record_failure(email)
        self.by_ip.record_failure(ip)

    def record_success(self, email: str) -> None:
        self.by_email.reset(email)


_limiter: LoginLimiter | None = None


def get_login_limiter() -> LoginLimiter:
    global _limiter
    if _limiter is None:
        s = get_settings()
        _limiter = LoginLimiter(s.login_max_failures_per_email, s.login_max_failures_per_ip, s.login_window_seconds)
    return _limiter


def set_login_limiter(limiter: LoginLimiter | None) -> None:
    """Replace (or with None, reset so it is rebuilt from settings). Used by tests."""
    global _limiter
    _limiter = limiter


def client_ip(request: Request) -> str:
    """The peer address; X-Forwarded-For is only consulted when TRUST_FORWARDED_FOR is on, and then
    only its LAST entry (the one appended by our own proxy; earlier entries are client-controlled)."""
    peer = request.client.host if request.client else "unknown"
    if get_settings().trust_forwarded_for:
        forwarded = request.headers.get("x-forwarded-for", "")
        last = forwarded.split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(last))
        except ValueError:
            pass
    return peer
