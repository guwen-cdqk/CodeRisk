import logging.config
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CODERISK_", env_file=ROOT / ".env", extra="ignore"
    )
    app_name: str = "CodeRisk"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    mock_enabled: bool = True
    review_db: Path = ROOT / "reviews.sqlite3"
    github_token: SecretStr | None = None
    github_publish_enabled: bool = False
    retry_token: SecretStr | None = None
    github_allowed_repositories: frozenset[str] = frozenset()
    github_webhook_secret: SecretStr | None = None
    github_webhook_delivery_db: Path = ROOT / "webhook-deliveries.sqlite3"

    @model_validator(mode="after")
    def separate_databases(self) -> "Settings":
        reviews = self.review_db.resolve()
        deliveries = self.github_webhook_delivery_db.resolve()
        if reviews == deliveries or (
            reviews.exists() and deliveries.exists() and reviews.samefile(deliveries)
        ):
            raise ValueError("review and delivery stores require different database files")
        return self


def configure_logging(level: str) -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"default": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
            "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "default"}},
            "root": {"level": level, "handlers": ["console"]},
            "loggers": {"httpx": {"level": "WARNING"}},
        }
    )
