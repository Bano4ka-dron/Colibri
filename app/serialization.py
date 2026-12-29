"""Сериализация JSON: корректная обработка Decimal из DynamoDB."""

from __future__ import annotations

import json
from decimal import Decimal
from enum import Enum
from typing import Any

from fastapi.responses import JSONResponse


def _decimal_to_number(value: Decimal) -> int | float:
    """Decimal -> JSON-число (целые значения отдаём как int, дробные как float)."""

    if value == value.to_integral_value():
        return int(value)
    return float(value)


def json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _decimal_to_number(obj)
    if isinstance(obj, Enum):
        return obj.value
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class CustomJSONResponse(JSONResponse):
    """JSON-ответ с кастомным энкодером для Decimal/Enum."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            default=json_default,
        ).encode("utf-8")


def normalize(value: Any) -> Any:
    """Рекурсивно приводит Enum к значению, оставляя Decimal для энкодера."""

    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(v) for v in value]
    return value


def model_to_dict(model: Any) -> dict[str, Any]:
    """Pydantic-модель -> dict, готовый для CustomJSONResponse."""

    return normalize(model.model_dump(mode="python"))
