"""PIN-авторизация сотрудников, блокировка после 3 неверных попыток (TTL 300 c)."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..auth import AuthUser, require_auth
from ..config import get_settings
from ..converters import now_ms
from ..db import login_attempts_table, users_table
from ..errors import ProblemException
from ..schemas import LoginRequest, LoginResponse
from ..security import create_access_token, verify_pin
from ..serialization import CustomJSONResponse, model_to_dict

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _attempt_key(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    return f"login:{host}"


def _get_active_block(key: str, now_sec: int) -> dict[str, Any] | None:
    table = login_attempts_table()
    item = table.get_item(Key={"attempt_key": key}).get("Item")
    if not item:
        return None
    expires = int(item.get("expires_at", item.get("ttl", 0)) or 0)
    blocked_until = int(item.get("blocked_until", 0) or 0)
    # TTL в DynamoDB удаляется асинхронно, поэтому просроченную запись игнорируем.
    if expires and expires <= now_sec and blocked_until <= now_sec:
        try:
            table.delete_item(Key={"attempt_key": key})
        except Exception:
            pass
        return None
    if blocked_until and blocked_until > now_sec:
        return item
    return None


def _register_failure(key: str) -> dict[str, int]:
    settings = get_settings()
    table = login_attempts_table()
    now_sec = int(time.time())
    expires_at = now_sec + settings.login_lock_seconds
    response = table.update_item(
        Key={"attempt_key": key},
        UpdateExpression=(
            "ADD attempts :one "
            "SET updated_at = :now_ms, #ttl = :ttl, expires_at = :expires_at, "
            "blocked_until = if_not_exists(blocked_until, :zero)"
        ),
        ExpressionAttributeNames={"#ttl": "ttl"},
        ExpressionAttributeValues={
            ":one": 1,
            ":now_ms": now_ms(),
            ":ttl": expires_at,
            ":expires_at": expires_at,
            ":zero": 0,
        },
        ReturnValues="ALL_NEW",
    )
    attrs = response.get("Attributes", {})
    attempts = int(attrs.get("attempts", 1))
    if attempts >= settings.login_max_attempts:
        table.update_item(
            Key={"attempt_key": key},
            UpdateExpression="SET blocked_until = :blocked, #ttl = :ttl, expires_at = :expires_at",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={
                ":blocked": expires_at,
                ":ttl": expires_at,
                ":expires_at": expires_at,
            },
        )
    return {"attempts": attempts, "blocked_until": expires_at if attempts >= settings.login_max_attempts else 0}


def _clear_attempts(key: str) -> None:
    try:
        login_attempts_table().delete_item(Key={"attempt_key": key})
    except Exception:
        pass


@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Вход сотрудника по PIN",
    description=(
        "Проверяет 4-значный PIN по bcrypt-хэшу из colibri_users. "
        "После 3 неверных попыток вход блокируется на 5 минут "
        "(TTL-запись в colibri_login_attempts). Уволенный сотрудник (FIRED) "
        "не может войти даже с верным PIN."
    ),
)
def login(payload: LoginRequest, request: Request) -> CustomJSONResponse:
    settings = get_settings()
    key = _attempt_key(request)
    now_sec = int(time.time())

    blocked = _get_active_block(key, now_sec)
    if blocked is not None:
        retry_after = max(1, int(blocked.get("blocked_until", now_sec)) - now_sec)
        raise ProblemException(
            429,
            "Too Many Requests",
            "Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    pin = payload.pin
    table = users_table()
    scanned: list[dict[str, Any]] = []
    scan_kwargs: dict[str, Any] = {}
    while True:
        response = table.scan(**scan_kwargs)
        scanned.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key

    matched: dict[str, Any] | None = None
    for user in scanned:
        pin_hash = user.get("pin_hash")
        if pin_hash and verify_pin(pin, pin_hash):
            matched = user
            break

    if matched is None:
        info = _register_failure(key)
        detail = "Invalid PIN"
        if info["attempts"] >= settings.login_max_attempts:
            detail = (
                "Invalid PIN. Login is blocked for "
                f"{settings.login_lock_seconds // 60} minutes after "
                f"{settings.login_max_attempts} failed attempts."
            )
        raise ProblemException(401, "Unauthorized", detail)

    if matched.get("status") == "FIRED":
        _clear_attempts(key)
        raise ProblemException(
            403,
            "Account is fired",
            "Employee account is fired; access is denied",
        )

    _clear_attempts(key)
    user_id = str(matched["user_id"])
    token = create_access_token(user_id)
    body = {
        "access_token": token,
        "token": token,
        "token_type": "bearer",
        "expires_in": settings.auth_token_ttl_seconds,
        "user_id": user_id,
        "full_name": matched.get("full_name"),
        "role": matched.get("role"),
        "status": matched.get("status"),
        "branch_id": matched.get("branch_id"),
        "user": {
            "user_id": user_id,
            "full_name": matched.get("full_name"),
            "role": matched.get("role"),
            "status": matched.get("status"),
            "branch_id": matched.get("branch_id"),
        },
    }
    return CustomJSONResponse(content=body)


@router.post("/logout", summary="Выход (клиент удаляет токен)")
def logout() -> CustomJSONResponse:
    return CustomJSONResponse(content={"ok": True})


@router.get("/me", summary="Текущий сотрудник")
def me(user: AuthUser = Depends(require_auth)) -> CustomJSONResponse:
    return CustomJSONResponse(
        content={
            "user_id": user.user_id,
            "full_name": user.full_name,
            "role": user.role,
            "status": user.status,
            "branch_id": user.branch_id,
        }
    )
