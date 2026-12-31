"""Сервис смен: хранение по ТЗ (числовые timestamp), совместимость Stage 1, автозакрытие."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError

from ..config import get_settings
from ..converters import ms_to_iso, now_ms, sanitize_for_dynamo, value_to_ms
from ..db import notifications_table, sales_table, shifts_table, users_table
from ..serialization import normalize

logger = logging.getLogger(__name__)

OPEN_STATUS = "OPEN"
CLOSED_STATUS = "CLOSED"


def _is_conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def scan_shifts() -> list[dict[str, Any]]:
    table = shifts_table()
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


def scan_sales() -> list[dict[str, Any]]:
    table = sales_table()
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


def get_shift(shift_id: str) -> dict[str, Any] | None:
    return shifts_table().get_item(Key={"shift_id": shift_id}).get("Item")


def shift_opener_id(shift: dict[str, Any]) -> str | None:
    return shift.get("opener_id") or shift.get("primary_seller_id")


def shift_partner_id(shift: dict[str, Any]) -> str | None:
    return shift.get("partner_id") or shift.get("partner_seller_id")


def shift_store_id(shift: dict[str, Any]) -> str | None:
    return shift.get("store_id") or shift.get("branch_id")


def shift_last_activity_ms(shift: dict[str, Any]) -> int:
    raw = shift.get("last_activity")
    value = value_to_ms(raw) if raw is not None else None
    if value is not None:
        return value
    raw_opened = shift.get("opened_at")
    value = value_to_ms(raw_opened) if raw_opened is not None else None
    return value or 0


def to_shift_dict(shift: dict[str, Any]) -> dict[str, Any]:
    """DynamoDB-элемент -> API-словарь (ISO для старых полей + новые поля ТЗ)."""

    clean = dict(shift)
    clean["store_id"] = shift_store_id(clean)
    clean["primary_seller_id"] = shift_opener_id(clean)
    clean["partner_seller_id"] = shift_partner_id(clean)
    clean["opener_id"] = shift_opener_id(clean)
    clean["partner_id"] = shift_partner_id(clean)
    partner = shift_partner_id(clean)
    clean["distribution_mode"] = clean.get("distribution_mode") or (
        "SPLIT_50_50" if partner else "SOLO"
    )
    clean.setdefault("split_ratio", "50/50" if partner else "100/0")
    clean["opened_at_ts"] = value_to_ms(clean.get("opened_at"))
    clean["closed_at_ts"] = value_to_ms(clean.get("closed_at"))
    clean["last_activity_ts"] = shift_last_activity_ms(clean) or None
    clean["opened_at"] = ms_to_iso(clean.get("opened_at")) or clean.get("opened_at")
    clean["closed_at"] = ms_to_iso(clean.get("closed_at"))
    clean["last_activity"] = ms_to_iso(clean.get("last_activity")) or ms_to_iso(clean.get("opened_at"))
    clean.setdefault("status", OPEN_STATUS)
    clean["auto_closed"] = bool(clean.get("auto_closed", False))
    clean.setdefault("snapshot_sales_total", Decimal("0"))
    if clean.get("partner_seller_id") is None:
        clean["partner_seller_id"] = None
    if clean.get("partner_id") is None:
        clean["partner_id"] = None
    # Убираем служебные поля, не входящие в ответ.
    for extra in ("opened_at_iso", "closed_at_iso"):
        clean.pop(extra, None)
    return normalize(clean)


def touch_shift(shift_id: str | None, at_ms: int | None = None) -> bool:
    """Обновляет last_activity открытой смены при любом API-запросе с shift_id."""

    if not shift_id:
        return False
    try:
        shifts_table().update_item(
            Key={"shift_id": shift_id},
            UpdateExpression="SET last_activity = :now",
            ConditionExpression="attribute_exists(shift_id) AND #status = :open",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":now": at_ms if at_ms is not None else now_ms(),
                ":open": OPEN_STATUS,
            },
        )
        return True
    except ClientError as exc:
        if not _is_conditional_failed(exc):
            logger.debug("touch_shift failed: %s", exc)
        return False
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("touch_shift error: %s", exc)
        return False


def compute_shift_sales(shift_id: str) -> tuple[Decimal, list[dict[str, Any]]]:
    sales = [s for s in scan_sales() if s.get("shift_id") == shift_id]
    total = sum((Decimal(str(s.get("total_amount", 0))) for s in sales), Decimal("0"))
    return total, sales


def create_notification(
    *,
    notification_type: str,
    message: str,
    shift_id: str | None = None,
    store_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> list[str]:
    """Создаёт уведомление директору/администратору (ADMIN/MANAGER)."""

    now = now_ms()
    table = notifications_table()
    recipients: list[tuple[str | None, str]] = []
    try:
        users = users_table().scan()
        for user in users.get("Items", []):
            if user.get("status", "ACTIVE") == "ACTIVE" and user.get("role") in ("ADMIN", "MANAGER"):
                recipients.append((str(user.get("user_id")), str(user.get("role"))))
    except Exception as exc:  # pragma: no cover
        logger.debug("notification user scan failed: %s", exc)
    if not recipients:
        recipients.append(("*", "ADMIN"))

    created: list[str] = []
    for recipient_id, role in recipients:
        notification_id = str(uuid4())
        item: dict[str, Any] = {
            "notification_id": notification_id,
            "recipient_id": recipient_id,
            "recipient_role": role,
            "type": notification_type,
            "message": message,
            "shift_id": shift_id,
            "store_id": store_id,
            "created_at": now,
            "read": False,
        }
        if extra:
            item.update(extra)
        table.put_item(Item=sanitize_for_dynamo(item))
        created.append(notification_id)
    return created


def close_shift_record(
    shift: dict[str, Any],
    *,
    closed_at: int,
    auto_closed: bool,
    snapshot_total: Decimal | None = None,
    close_reason: str | None = None,
) -> dict[str, Any] | None:
    """Закрывает смену условным update (защита от гонок). Возвращает обновлённую запись."""

    shift_id = str(shift["shift_id"])
    if snapshot_total is None:
        snapshot_total, _ = compute_shift_sales(shift_id)
    update_expr = (
        "SET #status = :closed, closed_at = :closed_at, auto_closed = :auto, "
        "snapshot_sales_total = :total, last_activity = :closed_at"
    )
    names = {"#status": "status"}
    values: dict[str, Any] = {
        ":closed": CLOSED_STATUS,
        ":open": OPEN_STATUS,
        ":closed_at": closed_at,
        ":auto": auto_closed,
        ":total": sanitize_for_dynamo(snapshot_total),
    }
    if close_reason:
        update_expr += ", close_reason = :reason"
        values[":reason"] = close_reason
    try:
        response = shifts_table().update_item(
            Key={"shift_id": shift_id},
            UpdateExpression=update_expr,
            ConditionExpression="attribute_exists(shift_id) AND #status = :open",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
        return response["Attributes"]
    except ClientError as exc:
        if _is_conditional_failed(exc):
            return None
        raise


def auto_close_stale_shifts(now_override_ms: int | None = None) -> list[dict[str, Any]]:
    """Закрывает открытые смены без активности более 3 часов и уведомляет ADMIN/MANAGER."""

    settings = get_settings()
    now = now_override_ms if now_override_ms is not None else now_ms()
    timeout_ms = settings.shift_inactivity_timeout_hours * 3600 * 1000
    closed: list[dict[str, Any]] = []
    for shift in scan_shifts():
        if shift.get("status", OPEN_STATUS) != OPEN_STATUS:
            continue
        last_activity = shift_last_activity_ms(shift)
        if last_activity and now - last_activity <= timeout_ms:
            continue
        updated = close_shift_record(
            shift,
            closed_at=now,
            auto_closed=True,
            close_reason="INACTIVITY",
        )
        if not updated:
            continue
        closed.append(updated)
        opener = shift_opener_id(updated) or "unknown"
        store = shift_store_id(updated) or "unknown"
        create_notification(
            notification_type="SHIFT_AUTO_CLOSED",
            message=(
                f"Смена {updated.get('shift_id')} в {store} автоматически закрыта "
                f"по бездействию более {settings.shift_inactivity_timeout_hours} ч "
                f"(открыл: {opener})."
            ),
            shift_id=str(updated.get("shift_id")),
            store_id=store,
            extra={"auto_closed": True, "reason": "INACTIVITY"},
        )
    return closed
