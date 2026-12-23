"""Application configuration loaded from environment variables."""
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "ClearDispatch"
    AGENCY_NAME: str = "Suman Technologies"
    AGENCY_POSTAL_ADDRESS: str = "100 Montgomery St, Suite 1500, San Francisco, CA 94104"
    BASE_URL: str = "http://localhost:8000"

    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ENCRYPTION_KEY: str = "dev-encryption-key-change-in-prod"

    # Created as the first administrator if there isn't one yet.
    ADMIN_EMAIL: str = ""

    DATABASE_URL: str = "sqlite:///./smtp_web_app.db"

    DAILY_LIMIT: int = 500
    WINDOW_DAYS: int = 30
    SEND_DELAY_SECONDS: float = 1.0  # shortest gap between two emails
    MAX_ATTACHMENT_MB: int = 10

    UPLOAD_DIR: str = str(Path(__file__).resolve().parent.parent / "uploads")

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


PLACEHOLDER_WORDS = ("change", "replace", "dev-")


def check_secrets(settings: Settings) -> None:
    """Refuse to run on a public address with the example keys, which anyone could look up."""
    local = any(host in settings.BASE_URL for host in ("//localhost", "//127.0.0.1"))
    for key in ("SECRET_KEY", "ENCRYPTION_KEY"):
        value = getattr(settings, key)
        if not local and (len(value) < 32 or any(word in value.lower() for word in PLACEHOLDER_WORDS)):
            raise RuntimeError(f"Set {key} to a random value of at least 32 characters in .env before going live.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
