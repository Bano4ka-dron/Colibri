"""Аутентификация и RBAC (server-side validation)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Header, Request

from .db import users_table
from .errors import ProblemException
from .security import decode_access_token

# Легаси mock-auth (X-Seller-ID) для обратной совместимости MVP-эндпоинтов.
# Используется только если такого пользователя нет в colibri_users.
LEGACY_MOCK_ROLES: dict[str, str] = {
    "u_elena": "ADMIN",
    "u_admin": "ADMIN",
    "u_director": "ADMIN",
    "u_anna": "SELLER",
    "u_marta": "SELLER",
    "u_igor": "SELLER",
}


@dataclass
class AuthUser:
    user_id: str
    role: str
    status: str
    full_name: str | None = None
    branch_id: str | None = None
    legacy: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "ADMIN"

    @property
    def can_manage(self) -> bool:
        return self.role in ("ADMIN", "MANAGER")


def get_user_record(user_id: str) -> dict[str, Any] | None:
    return users_table().get_item(Key={"user_id": user_id}).get("Item")


def _from_record(record: dict[str, Any]) -> AuthUser:
    return AuthUser(
        user_id=str(record["user_id"]),
        role=str(record.get("role", "SELLER")),
        status=str(record.get("status", "ACTIVE")),
        full_name=record.get("full_name"),
        branch_id=record.get("branch_id"),
        legacy=False,
    )


def resolve_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    x_session_token: str | None = Header(default=None, alias="X-Session-Token"),
    x_seller_id: str | None = Header(default=None, alias="X-Seller-ID"),
) -> AuthUser | None:
    """Определяет пользователя по Bearer-токену или X-Seller-ID.

    Возвращает None, если аутентификация не предоставлена.
    Для FIRED-сотрудника вход запрещён немедленно (даже по старому токену).
    """

    token: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_session_token:
        token = x_session_token.strip()

    if token:
        user_id = decode_access_token(token)
        if not user_id:
            raise ProblemException(401, "Unauthorized", "Invalid or expired access token")
        record = get_user_record(user_id)
        if not record:
            raise ProblemException(401, "Unauthorized", "User not found")
        if record.get("status") == "FIRED":
            raise ProblemException(
                403,
                "Account is fired",
                "Employee account is fired; access is denied",
            )
        return _from_record(record)

    if x_seller_id and x_seller_id.strip():
        seller_id = x_seller_id.strip()
        record = get_user_record(seller_id)
        if record:
            if record.get("status") == "FIRED":
                raise ProblemException(
                    403,
                    "Account is fired",
                    "Employee account is fired; access is denied",
                )
            return _from_record(record)
        # Легаси-режим Stage 1/2 без таблицы пользователей.
        return AuthUser(
            user_id=seller_id,
            role=LEGACY_MOCK_ROLES.get(seller_id, "SELLER"),
            status="ACTIVE",
            full_name=seller_id,
            branch_id=None,
            legacy=True,
        )

    return None


def require_auth(
    user: AuthUser | None = Depends(resolve_auth),
) -> AuthUser:
    if user is None:
        raise ProblemException(401, "Unauthorized", "Authentication required")
    return user


def require_manager(user: AuthUser = Depends(require_auth)) -> AuthUser:
    if not user.can_manage:
        raise ProblemException(
            403,
            "Forbidden",
            "Only MANAGER or ADMIN can perform this action",
        )
    return user


def require_admin(user: AuthUser = Depends(require_auth)) -> AuthUser:
    if not user.is_admin:
        raise ProblemException(403, "Forbidden", "Only ADMIN can perform this action")
    return user
