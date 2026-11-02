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

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


MIN_SECRET_KEY_LENGTH = 32


@lru_cache
def get_settings() -> Settings:
    return Settings()
