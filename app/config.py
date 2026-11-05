from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DRIVER_URL_PREFIX = "postgresql+psycopg2://"


def normalize_database_url(url: str) -> str:
    """Hosting providers (Render, Heroku, ...) hand out `postgres://` or `postgresql://` URLs; SQLAlchemy
    needs the driver named. Only those two bare schemes are rewritten: an explicit driver
    (`postgresql+psycopg2://`, `postgresql+asyncpg://`, ...) is left exactly as given. The URL (it
    contains the password) is never logged or put in an error message."""
    url = url.strip()
    for bare in ("postgresql://", "postgres://"):
        if url.startswith(bare):
            return DRIVER_URL_PREFIX + url[len(bare):]
    return url


# Values that ship in the documentation / .env.example and so are publicly known. A SECRET_KEY that
# contains one of these markers, or equals one of these keys (case-insensitive), is a placeholder.
PLACEHOLDER_SECRET_MARKERS = ("change-me", "generate-with")
PLACEHOLDER_SECRET_KEYS = frozenset({
    "change-me",
    "change-me-generate-with-openssl-rand-hex-32",  # the previous .env.example value
})


def is_placeholder_secret(value: str) -> bool:
    low = value.strip().lower()
    return low in PLACEHOLDER_SECRET_KEYS or any(m in low for m in PLACEHOLDER_SECRET_MARKERS)


class Settings(BaseSettings):
    # hide_input_in_errors: a validation error (e.g. SECRET_KEY missing) must not echo the input values,
    # which include DATABASE_URL (it carries the password).
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str = "postgresql+psycopg2://asan@localhost:5432/floraos_panel"
    secret_key: str
    access_token_expire_minutes: int = 720
    # Comma-separated list of allowed browser origins (scheme + host [+ port], no path, no trailing
    # slash), e.g. "https://panel.example.com". Never "*": production must name the frontend origin.
    cors_origins: str = "http://localhost:5173"

    # Interactive API docs (/docs, /redoc, /openapi.json). On for dev; set DOCS_ENABLED=false in production.
    docs_enabled: bool = True

    # Public self-registration (POST /auth/register). Default on so dev, tests and the demo keep
    # working; production should set REGISTRATION_ENABLED=false and provision owners with
    # `python -m scripts.create_shop`.
    registration_enabled: bool = True

    # Failed-login throttling (in-process, see app/ratelimit.py for the limits of that).
    login_max_failures_per_email: int = 5
    login_max_failures_per_ip: int = 5
    login_window_seconds: int = 900
    # Only enable behind exactly one reverse proxy that sets X-Forwarded-For; otherwise any client
    # can spoof the header and dodge (or aim) the per-IP limit.
    trust_forwarded_for: bool = False

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, v: str) -> str:
        return normalize_database_url(v)

    @property
    def cors_list(self) -> list[str]:
        # A trailing slash is a classic mistake ("https://x.com/" never matches the browser's Origin).
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]


MIN_SECRET_KEY_LENGTH = 32


@lru_cache
def get_settings() -> Settings:
    return Settings()
