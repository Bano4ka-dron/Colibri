"""Эндпоинты управления рабочими сменами."""

from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi import APIRouter, Body, Depends, Query

from ..converters import now_iso, sanitize_for_dynamo, to_shift_dict
from ..db import shifts_table
from ..deps import get_seller_id
from ..errors import ProblemException
from ..schemas import (
    DistributionMode,
    ShiftCloseRequest,
    ShiftHistoryResponse,
    ShiftOpenRequest,
    ShiftOut,
    StoreId,
)
from ..serialization import CustomJSONResponse

router = APIRouter(prefix="/api/v1/shifts", tags=["shifts"])

OPEN_STATUS = "OPEN"
CLOSED_STATUS = "CLOSED"
ACTIVE_INDEX = "active_shifts_index"


def _is_conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _scan_all_shifts() -> list[dict[str, Any]]:
    table = shifts_table()
    items: list[dict[str, Any]] = []
    scan_kwargs: dict[str, Any] = {}
    while True:
        response = table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return items


def _parse_iso_datetime(value: str, *, end_of_day: bool = False) -> datetime:
    """Парсит дату/время ISO 8601. Дата без времени трактуется как UTC."""

    text = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            d = date.fromisoformat(text)
            t = time.max if end_of_day else time.min
            return datetime.combine(d, t, tzinfo=timezone.utc)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError as exc:
        raise ProblemException(
            422,
            "Validation Error",
            f"Invalid date/time value: {value!r}. Expected ISO 8601 date or datetime",
            errors=[
                {
                    "loc": "query.date",
                    "msg": f"Invalid ISO 8601 value: {value}",
                    "type": "value_error",
                }
            ],
        ) from exc


def _parse_stored_dt(value: str) -> datetime:
    return _parse_iso_datetime(value)


def _encode_cursor(offset: int) -> str:
    payload = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_cursor(cursor: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        offset = payload["offset"]
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("bad offset")
        return offset
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise ProblemException(
            422,
            "Validation Error",
            "Invalid pagination cursor",
            errors=[{"loc": "query.cursor", "msg": "Invalid cursor", "type": "value_error"}],
        ) from exc


@router.post(
    "/open",
    status_code=201,
    response_model=ShiftOut,
    summary="Открытие смены",
    description=(
        "Открывает смену. Если передан partner_seller_id — distribution_mode=SPLIT_50_50, "
        "иначе SOLO. Нельзя открыть смену, если у продавца (или напарника) уже есть OPEN-смена "
        "или в магазине уже есть открытая смена. Повторный вызов с теми же параметрами "
        "идемпотентен: возвращает существующую смену (200) и не создаёт дубликат."
    ),
)
def open_shift(
    payload: ShiftOpenRequest,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = shifts_table()
    partner = payload.partner_seller_id
    involved = {payload.primary_seller_id}
    if partner:
        involved.add(partner)

    open_shifts = [s for s in _scan_all_shifts() if s.get("status") == OPEN_STATUS]

    # 1. Проверка магазина (идемпотентность или конфликт).
    store_open = next(
        (s for s in open_shifts if s.get("store_id") == payload.store_id.value),
        None,
    )
    if store_open is not None:
        same_request = (
            store_open.get("primary_seller_id") == payload.primary_seller_id
            and store_open.get("partner_seller_id") == partner
        )
        if same_request:
            return CustomJSONResponse(
                content=to_shift_dict(store_open),
                status_code=200,
                headers={"Idempotent-Replayed": "true"},
            )
        raise ProblemException(
            409,
            "Store already has an active shift",
            (
                f"Store {payload.store_id.value} already has an open shift "
                f"{store_open.get('shift_id')}"
            ),
        )

    # 2. Проверка, что ни у одного из продавцов нет открытой смены в другом магазине.
    for shift in open_shifts:
        shift_sellers = {
            shift.get("primary_seller_id"),
            shift.get("partner_seller_id"),
        } - {None}
        overlap = involved & shift_sellers
        if overlap:
            sellers = ", ".join(sorted(overlap))
            raise ProblemException(
                409,
                "Seller already has an active shift",
                (
                    f"Seller(s) {sellers} already have an open shift "
                    f"{shift.get('shift_id')} in store {shift.get('store_id')}"
                ),
            )

    shift_id = str(uuid4())
    item: dict[str, Any] = {
        "shift_id": shift_id,
        "store_id": payload.store_id.value,
        "primary_seller_id": payload.primary_seller_id,
        "distribution_mode": (
            DistributionMode.SPLIT_50_50.value if partner else DistributionMode.SOLO.value
        ),
        "opened_at": now_iso(),
        "status": OPEN_STATUS,
        "snapshot_sales_total": Decimal("0"),
    }
    if partner:
        item["partner_seller_id"] = partner

    try:
        table.put_item(
            Item=sanitize_for_dynamo(item),
            ConditionExpression="attribute_not_exists(shift_id)",
        )
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409,
                "Shift id collision",
                "Shift could not be created, please retry",
            ) from exc
        raise

    return CustomJSONResponse(
        content=to_shift_dict(item),
        status_code=201,
        headers={"Location": f"/api/v1/shifts/{shift_id}"},
    )


@router.post(
    "/{shift_id}/close",
    response_model=ShiftOut,
    summary="Закрытие смены",
    description=(
        "Фиксирует closed_at, status=CLOSED и snapshot_sales_total. "
        "Сумма продаж передаётся в теле запроса (по умолчанию 0), т.к. модуль продаж вне этапа 1."
    ),
)
def close_shift(
    shift_id: str,
    payload: ShiftCloseRequest | None = Body(default=None),
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = shifts_table()
    existing = table.get_item(Key={"shift_id": shift_id}).get("Item")
    if not existing:
        raise ProblemException(404, "Shift not found", f"Shift {shift_id} not found")
    if existing.get("status") == CLOSED_STATUS:
        raise ProblemException(409, "Shift is already closed", f"Shift {shift_id} is already closed")

    total = payload.snapshot_sales_total if payload is not None else Decimal("0")

    try:
        response = table.update_item(
            Key={"shift_id": shift_id},
            UpdateExpression=(
                "SET #status = :closed, closed_at = :now, snapshot_sales_total = :total"
            ),
            ConditionExpression="attribute_exists(shift_id) AND #status = :open",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":closed": CLOSED_STATUS,
                ":open": OPEN_STATUS,
                ":now": now_iso(),
                ":total": sanitize_for_dynamo(total),
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409, "Shift is already closed", f"Shift {shift_id} is already closed"
            ) from exc
        raise

    return CustomJSONResponse(content=to_shift_dict(response["Attributes"]))


@router.get(
    "/active/{store_id}",
    response_model=ShiftOut,
    summary="Текущая (открытая) смена магазина",
    description="Используется POS-терминалом для определения, кому записывать продажу.",
)
def get_active_shift(
    store_id: StoreId,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = shifts_table()
    response = table.query(
        IndexName=ACTIVE_INDEX,
        KeyConditionExpression="store_id = :store AND #status = :open",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":store": store_id.value,
            ":open": OPEN_STATUS,
        },
    )
    items = response.get("Items", [])
    if not items:
        raise ProblemException(
            404,
            "No active shift",
            f"There is no open shift for store {store_id.value}",
        )
    return CustomJSONResponse(content=to_shift_dict(items[0]))


@router.get(
    "/history",
    response_model=ShiftHistoryResponse,
    summary="История смен",
    description=(
        "Пагинация (limit + cursor), фильтрация по seller_id (primary или partner) "
        "и date range по opened_at (date_from / date_to, ISO 8601)."
    ),
)
def get_shift_history(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, description="Курсор из next_cursor предыдущей страницы"),
    seller_id: str | None = Query(default=None, description="ID продавца (primary или partner)"),
    date_from: str | None = Query(default=None, description="Начало периода (ISO 8601)"),
    date_to: str | None = Query(default=None, description="Конец периода (ISO 8601)"),
    _seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    dt_from = _parse_iso_datetime(date_from, end_of_day=False) if date_from else None
    dt_to = _parse_iso_datetime(date_to, end_of_day=True) if date_to else None
    if dt_from and dt_to and dt_from > dt_to:
        raise ProblemException(
            422,
            "Validation Error",
            "date_from must not be later than date_to",
            errors=[
                {"loc": "query.date_from", "msg": "date_from > date_to", "type": "value_error"}
            ],
        )
    offset = _decode_cursor(cursor) if cursor else 0

    filtered: list[tuple[datetime, dict[str, Any]]] = []
    for shift in _scan_all_shifts():
        if seller_id and seller_id not in (
            shift.get("primary_seller_id"),
            shift.get("partner_seller_id"),
        ):
            continue
        opened_raw = shift.get("opened_at")
        if not isinstance(opened_raw, str):
            continue
        try:
            opened_dt = _parse_stored_dt(opened_raw)
        except ProblemException:
            continue
        if dt_from and opened_dt < dt_from:
            continue
        if dt_to and opened_dt > dt_to:
            continue
        filtered.append((opened_dt, shift))

    filtered.sort(key=lambda pair: pair[0], reverse=True)
    total = len(filtered)
    page = filtered[offset : offset + limit]
    next_cursor = _encode_cursor(offset + limit) if offset + limit < total else None

    return CustomJSONResponse(
        content={
            "items": [to_shift_dict(shift) for _, shift in page],
            "total": total,
            "limit": limit,
            "next_cursor": next_cursor,
        }
    )
