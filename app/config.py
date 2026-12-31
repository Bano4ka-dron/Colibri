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
    app_version: str = "3.0.0"

    # DynamoDB
    dynamodb_endpoint_url: str | None = None
    aws_region: str = "us-east-1"
    aws_access_key_id: str = "local"
    aws_secret_access_key: str = "local"
    products_table: str = "colibri_products"
    shifts_table: str = "colibri_shifts"
    users_table: str = "colibri_users"
    sales_table: str = "colibri_sales"
    approvals_table: str = "colibri_discount_approvals"
    sale_drafts_table: str = "colibri_sale_drafts"
    login_attempts_table: str = "colibri_login_attempts"
    notifications_table: str = "colibri_notifications"
    category_rules_table: str = "colibri_category_rules"

    # Безопасность / PIN / сессии
    pin_bcrypt_rounds: int = 12
    auth_secret: str = "colibri-dev-secret-change-me"
    auth_token_ttl_seconds: int = 12 * 3600
    login_max_attempts: int = 3
    login_lock_seconds: int = 300

    # Смены / автозакрытие
    shift_inactivity_timeout_hours: int = 3
    auto_close_interval_seconds: int = 300
    auto_close_enabled: bool = True

    # Скидки / маржа
    default_max_discount_pct: float = 10.0
    default_min_margin_pct: float = 0.0

    # Фотографии товаров: папка uploads/ в корне проекта рядом с index.html
    # (относительный путь резолвится от корня проекта; в Docker — bind mount /app/uploads).
    uploads_root: str = "uploads"
    max_photos_per_product: int = 10
    max_photo_size_mb: int = 10

    # Samosale loyalty — заглушка MVP (внешние интеграции не подключены).
    samosale_enabled: bool = False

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
