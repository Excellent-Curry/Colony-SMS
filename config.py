"""Environment-driven configuration. Secrets live in .env, never in code (NFR-03)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Core
    database_url: str = "sqlite:///./colony_sms.db"
    secret_key: str = "dev-only-change-me"
    https_only_cookies: bool = False
    scheduler_enabled: bool = True
    log_level: str = "INFO"

    # First administrator (created only when no admin exists yet).
    # If ADMIN_PASSWORD is empty, a random one is generated and printed once.
    admin_username: str = "admin"
    admin_password: str = ""

    # SMS gateway: "simulation" (nothing is sent) or "android"
    sms_gateway: str = "simulation"
    gateway_base_url: str = "http://192.168.1.50:8080"
    gateway_username: str = ""
    gateway_password: str = ""
    gateway_message_path: str = "/message"
    gateway_health_path: str = "/health"
    gateway_timeout: float = 15.0

    default_country_code: str = "+91"


@lru_cache
def get_settings() -> Settings:
    return Settings()
