from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    github_app_slug: str = ""
    github_app_id: int | None = None
    github_app_private_key_path: Path | None = None
    github_webhook_secret: SecretStr | None = None
    github_api_version: str = "2026-03-10"
    database_path: Path = Path("data/reviewlite.db")
    auto_publish: bool = False
    auto_review_on_pr: bool = True
    public_base_url: str = "http://127.0.0.1:8000"
    allow_private_processing: bool = False
    max_webhook_bytes: int = 2 * 1024 * 1024

    google_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    flash_model: str = ""
    pro_model: str = ""
    model_pricing_json_path: Path | None = None
    max_input_tokens_per_pr: int = Field(default=40000, gt=0)
    max_output_tokens_per_pr: int = Field(default=8000, gt=0)
    max_model_calls: int = Field(default=5, gt=0, le=5)
    max_pro_calls: int = Field(default=1, ge=0, le=1)
    max_context_rounds: int = Field(default=1, ge=0, le=3)
    max_tool_calls: int = Field(default=8, ge=0, le=8)
    max_estimated_cost_usd: float = Field(default=0.10, gt=0, allow_inf_nan=False)
    max_prs_per_account: int = Field(default=15, gt=0)
    worker_concurrency: int = Field(default=6, ge=1, le=20)
