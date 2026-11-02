from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg2://asan@localhost:5432/floraos_panel"
    secret_key: str
    access_token_expire_minutes: int = 720
    cors_origins: str = "http://localhost:5173"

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

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


MIN_SECRET_KEY_LENGTH = 32


@lru_cache
def get_settings() -> Settings:
    return Settings()
