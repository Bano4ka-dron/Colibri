"""Общие зависимости FastAPI."""

from __future__ import annotations

from fastapi import Header


def get_seller_id(
    x_seller_id: str | None = Header(
        default=None,
        alias="X-Seller-ID",
        description=(
            "Mock Auth для MVP: идентификатор сотрудника (например, u_anna или u_elena). "
            "Заменяет JWT/PIN. Не является криптографической проверкой."
        ),
    ),
) -> str:
    """Читает X-Seller-ID из заголовка.

    В MVP заголовок не блокирует запросы (упрощает отладку и Swagger UI),
    но зарезервирован как единая точка mock-аутентификации.
    """

    return (x_seller_id or "anonymous").strip() or "anonymous"
