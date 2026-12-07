from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    github_app_slug: str = ""
    github_app_id: int | None = None
    github_app_private_key_path: Path | None = None
    github_webhook_secret: SecretStr | None = None
    github_api_version: str = "2026-03-10"
    database_path: Path = Path("data/reviewlite.db")
    auto_publish: bool = False
    allow_private_processing: bool = False
    max_webhook_bytes: int = 2 * 1024 * 1024
