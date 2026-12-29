"""Преобразования между Pydantic-моделями и DynamoDB-элементами."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any


def now_iso() -> str:
    """Текущее время в ISO 8601 (UTC, миллисекунды, суффикс Z)."""

    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def sanitize_for_dynamo(value: Any) -> Any:
    """Убирает None, приводит Enum к значению, нормализует Decimal.

    Boto3 (resource-клиент DynamoDB) не принимает float и None в атрибутах.
    """

    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        exponent = value.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -2:
            return value.quantize(Decimal("0.01"))
        return value
    if isinstance(value, dict):
        return {
            key: sanitize_for_dynamo(val)
            for key, val in value.items()
            if val is not None
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_for_dynamo(item) for item in value]
    return value


def product_item_from_model(model: Any) -> dict[str, Any]:
    """Pydantic-модель товара -> элемент для DynamoDB."""

    return sanitize_for_dynamo(model.model_dump(mode="python"))


def to_public_product_dict(item: dict[str, Any]) -> dict[str, Any]:
    """Элемент DynamoDB -> публичный словарь без price_in."""

    from .schemas import PublicProductOut
    from .serialization import model_to_dict

    clean = {key: value for key, value in item.items() if key != "price_in"}
    return model_to_dict(PublicProductOut.model_validate(clean))


def to_admin_product_dict(item: dict[str, Any]) -> dict[str, Any]:
    from .schemas import ProductOut
    from .serialization import model_to_dict

    return model_to_dict(ProductOut.model_validate(item))


def to_shift_dict(item: dict[str, Any]) -> dict[str, Any]:
    from .schemas import ShiftOut
    from .serialization import model_to_dict

    clean = dict(item)
    clean.setdefault("partner_seller_id", None)
    clean.setdefault("closed_at", None)
    clean.setdefault("snapshot_sales_total", Decimal("0"))
    return model_to_dict(ShiftOut.model_validate(clean))
