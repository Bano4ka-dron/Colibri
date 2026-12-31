"""Уведомления директору/администратору (например, об автозакрытии смены)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..db import notifications_table
from ..errors import ProblemException
from ..serialization import CustomJSONResponse, normalize

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])


@router.get("", summary="Список уведомлений")
def list_notifications(
    recipient_id: str | None = Query(default=None),
    role: str | None = Query(default=None),
    unread_only: bool = Query(default=False),
) -> CustomJSONResponse:
    table = notifications_table()
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        response = table.scan(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    result = []
    for item in items:
        if recipient_id and item.get("recipient_id") not in (recipient_id, "*"):
            continue
        if role and item.get("recipient_role") not in (role, "*"):
            continue
        if unread_only and item.get("read"):
            continue
        result.append(item)
    result.sort(key=lambda n: int(n.get("created_at", 0) or 0), reverse=True)
    return CustomJSONResponse(content={"items": normalize(result), "total": len(result)})


@router.post("/{notification_id}/read", summary="Отметить уведомление прочитанным")
def mark_read(notification_id: str) -> CustomJSONResponse:
    table = notifications_table()
    existing = table.get_item(Key={"notification_id": notification_id}).get("Item")
    if not existing:
        raise ProblemException(404, "Notification not found", f"Notification {notification_id} not found")
    response = table.update_item(
        Key={"notification_id": notification_id},
        UpdateExpression="SET #read = :true",
        ExpressionAttributeNames={"#read": "read"},
        ExpressionAttributeValues={":true": True},
        ReturnValues="ALL_NEW",
    )
    return CustomJSONResponse(content=normalize(response["Attributes"]))


admin_router = APIRouter(prefix="/api/v1/admin", tags=["notifications"])


@admin_router.get("/notifications", include_in_schema=False)
def admin_notifications(
    recipient_id: str | None = Query(default=None),
    role: str | None = Query(default=None),
) -> CustomJSONResponse:
    return list_notifications(recipient_id=recipient_id, role=role, unread_only=False)
