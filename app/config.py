from functools import lru_cache
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки приложения. Читаются из переменных окружения и .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "COLIBRI Backend API"
    app_version: str = "2.0.0"

    # DynamoDB
    dynamodb_endpoint_url: str | None = None
    aws_region: str = "us-east-1"
    aws_access_key_id: str = "local"
    aws_secret_access_key: str = "local"
    products_table: str = "colibri_products"
    shifts_table: str = "colibri_shifts"

    # Фотографии товаров: папка uploads/ в корне проекта рядом с index.html
    # (относительный путь резолвится от корня проекта; в Docker — bind mount /app/uploads).
    uploads_root: str = "uploads"
    max_photos_per_product: int = 10
    max_photo_size_mb: int = 10

    @field_validator("dynamodb_endpoint_url", mode="before")
    @classmethod
    def _empty_endpoint_is_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
