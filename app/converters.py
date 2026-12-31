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


def now_ms() -> int:
    """Текущее время в epoch-миллисекундах (для timestamp-полей DynamoDB)."""

    return int(datetime.now(timezone.utc).timestamp() * 1000)


def ms_to_iso(value: Any) -> str | None:
    """epoch-миллисекунды (или ISO-строка) -> ISO 8601 UTC с суффиксом Z."""

    if value is None:
        return None
    if isinstance(value, str):
        # Старые записи хранили ISO-строку — возвращаем как есть.
        return value
    try:
        dt = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def value_to_ms(value: Any) -> int | None:
    """ISO-строка/число -> epoch-миллисекунды."""

    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        number = float(value)
        # Числа меньше 10^11 считаем секундами, иначе миллисекундами.
        return int(number * 1000) if number < 100_000_000_000 else int(number)
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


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
