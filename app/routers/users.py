"""HR: сотрудники, найм (PIN bcrypt), увольнение (soft delete), статистика."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Query

from ..auth import AuthUser, require_admin, resolve_auth
from ..converters import now_ms, sanitize_for_dynamo
from ..db import sales_table, users_table
from ..errors import ProblemException
from ..schemas import UserCreateRequest, UserRole, UserStatus
from ..security import generate_pin, hash_pin
from ..serialization import CustomJSONResponse, normalize

router = APIRouter(prefix="/api/v1/users", tags=["users"])


def public_user(record: dict[str, Any], *, pin: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "user_id": record.get("user_id"),
        "full_name": record.get("full_name"),
        "role": record.get("role"),
        "status": record.get("status", "ACTIVE"),
        "branch_id": record.get("branch_id"),
        "fired_at": record.get("fired_at"),
        "created_at": record.get("created_at"),
    }
    if pin is not None:
        body["pin"] = pin
    return normalize(body)


def _scan_users() -> list[dict[str, Any]]:
    table = users_table()
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        response = table.scan(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def users_table_is_empty() -> bool:
    return not bool(users_table().scan(Limit=1).get("Items", []))


def get_user_or_404(user_id: str) -> dict[str, Any]:
    item = users_table().get_item(Key={"user_id": user_id}).get("Item")
    if not item:
        raise ProblemException(404, "User not found", f"User {user_id} not found")
    return item


@router.post(
    "",
    status_code=201,
    summary="Добавить сотрудника (найм)",
    description=(
        "Создаёт сотрудника с автоматически сгенерированным 4-значным PIN. "
        "PIN хранится только как bcrypt-хэш и возвращается в ответе один раз. "
        "Создавать сотрудников может только ADMIN; первый сотрудник в пустой "
        "базе может быть создан без авторизации (bootstrap)."
    ),
)
def create_user(
    payload: UserCreateRequest,
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    empty = users_table_is_empty()
    if not empty:
        if actor is None:
            raise ProblemException(401, "Unauthorized", "Authentication required")
        if not actor.is_admin:
            raise ProblemException(403, "Forbidden", "Only ADMIN can create employees")

    pin = generate_pin()
    user_id = str(uuid4())
    now = now_ms()
    item = sanitize_for_dynamo(
        {
            "user_id": user_id,
            "pin_hash": hash_pin(pin),
            "role": payload.role.value,
            "status": UserStatus.ACTIVE.value,
            "full_name": payload.full_name,
            "branch_id": payload.branch_id,
            "created_at": now,
            "updated_at": now,
        }
    )
    users_table().put_item(Item=item, ConditionExpression="attribute_not_exists(user_id)")
    return CustomJSONResponse(
        content=public_user(item, pin=pin),
        status_code=201,
        headers={"Location": f"/api/v1/users/{user_id}"},
    )


@router.get("", summary="Список сотрудников")
def list_users(
    role: UserRole | None = Query(default=None),
    status: UserStatus | None = Query(default=None),
    branch_id: str | None = Query(default=None),
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    items = _scan_users()
    result = []
    for user in items:
        if role is not None and user.get("role") != role.value:
            continue
        if status is not None and user.get("status", "ACTIVE") != status.value:
            continue
        if branch_id is not None and user.get("branch_id") != branch_id:
            continue
        result.append(public_user(user))
    result.sort(key=lambda u: str(u.get("full_name") or ""))
    return CustomJSONResponse(content={"items": result, "total": len(result)})


@router.get("/{user_id}", summary="Карточка сотрудника")
def get_user(user_id: str) -> CustomJSONResponse:
    return CustomJSONResponse(content=public_user(get_user_or_404(user_id)))


def _fire_user(user_id: str, actor: AuthUser) -> CustomJSONResponse:
    if not actor.is_admin:
        raise ProblemException(403, "Forbidden", "Only ADMIN can fire employees")
    user = get_user_or_404(user_id)
    if user.get("status") == UserStatus.FIRED.value:
        return CustomJSONResponse(content=public_user(user))
    now = now_ms()
    response = users_table().update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET #status = :fired, fired_at = :now, updated_at = :now",
        ConditionExpression="attribute_exists(user_id)",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":fired": UserStatus.FIRED.value, ":now": now},
        ReturnValues="ALL_NEW",
    )
    return CustomJSONResponse(content=public_user(response["Attributes"]))


@router.post(
    "/{user_id}/fire",
    summary="Уволить сотрудника (soft delete)",
    description=(
        "Меняет status на FIRED и фиксирует fired_at. Запись НЕ удаляется; "
        "исторические продажи остаются привязанными через денормализацию. "
        "Вход сотрудника блокируется немедленно."
    ),
)
def fire_user(
    user_id: str,
    actor: AuthUser = Depends(require_admin),
) -> CustomJSONResponse:
    return _fire_user(user_id, actor)


@router.patch("/{user_id}/fire", summary="Уволить сотрудника (PATCH-алиас)")
def fire_user_patch(
    user_id: str,
    actor: AuthUser = Depends(require_admin),
) -> CustomJSONResponse:
    return _fire_user(user_id, actor)


@router.delete(
    "/{user_id}",
    summary="Удаление сотрудника запрещено",
    description="Физическое удаление сотрудников запрещено (ТЗ: soft delete через /fire).",
)
def delete_user(user_id: str) -> CustomJSONResponse:
    raise ProblemException(
        405,
        "Method Not Allowed",
        "Hard delete of users is prohibited. Use POST /api/v1/users/{user_id}/fire (soft delete).",
    )


@router.get(
    "/{user_id}/stats",
    summary="Статистика продаж сотрудника за период",
)
def user_stats(
    user_id: str,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> CustomJSONResponse:
    """sales_sum по денормализованным именам из продаж, без JOIN и без расчёта зарплаты."""

    from ..services.reports import build_sales_report

    report = build_sales_report(date_from=date_from, date_to=date_to, seller_id=user_id)
    bucket = next(
        (b for b in report["by_seller"] if str(b.get("seller_id")) == user_id),
        None,
    )
    if bucket is None:
        total = Decimal("0")
        sales_count = 0
        returns_count = 0
        actual_total = Decimal("0")
    else:
        total = bucket["sales_sum"]
        sales_count = bucket["sales_count"]
        returns_count = bucket["returns_count"]
        actual_total = bucket["actual_received_sum"]
    return CustomJSONResponse(
        content={
            "user_id": user_id,
            "sales_sum": total,
            "actual_received_sum": actual_total,
            "returns_count": returns_count,
            "sales_count": sales_count,
        }
    )
