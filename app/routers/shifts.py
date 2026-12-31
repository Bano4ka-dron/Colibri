"""Эндпоинты управления рабочими сменами (Stage 03: 3ч автозакрытие, отчёты, напарники)."""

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

from ..auth import AuthUser, require_auth, resolve_auth
from ..converters import now_ms, sanitize_for_dynamo, value_to_ms
from ..db import shifts_table, users_table
from ..deps import get_seller_id
from ..errors import ProblemException
from ..schemas import (
    DistributionMode,
    ShiftCloseRequest,
    ShiftHistoryResponse,
    ShiftOpenRequest,
    ShiftOut,
)
from ..serialization import CustomJSONResponse
from ..services.shifts_service import (
    CLOSED_STATUS,
    OPEN_STATUS,
    auto_close_stale_shifts,
    close_shift_record,
    compute_shift_sales,
    create_notification,
    get_shift,
    scan_shifts,
    shift_last_activity_ms,
    shift_opener_id,
    shift_partner_id,
    shift_store_id,
    to_shift_dict,
    touch_shift,
)

router = APIRouter(prefix="/api/v1/shifts", tags=["shifts"])

ACTIVE_INDEX = "active_shifts_index"


def _is_conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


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


def _all_users_by_id() -> dict[str, dict[str, Any]]:
    try:
        result: dict[str, dict[str, Any]] = {}
        kwargs: dict[str, Any] = {}
        while True:
            response = users_table().scan(**kwargs)
            for user in response.get("Items", []):
                result[str(user.get("user_id"))] = user
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return result
    except Exception:
        return {}


def _validate_shift_users(
    *,
    opener_id: str,
    partner_id: str | None,
    store_id: str,
) -> None:
    users = _all_users_by_id()
    if not users:
        return  # legacy Stage 1 режим без таблицы пользователей
    opener = users.get(opener_id)
    if not opener:
        raise ProblemException(404, "User not found", f"Opener {opener_id} not found")
    if opener.get("status") != "ACTIVE":
        raise ProblemException(403, "Account is fired", "Opener account is not active")
    branch = opener.get("branch_id") or store_id
    if partner_id:
        partner = users.get(partner_id)
        if not partner:
            raise ProblemException(404, "Partner not found", f"Partner {partner_id} not found")
        if partner.get("status") != "ACTIVE":
            raise ProblemException(409, "Partner is not active", "Partner must be an ACTIVE employee")
        if partner.get("role") != "SELLER":
            raise ProblemException(422, "Invalid partner", "Partner must have role SELLER")
        if str(partner.get("branch_id")) != str(branch):
            raise ProblemException(
                422,
                "Partner from another branch",
                "Partner must belong to the same branch as the opener",
            )


@router.post(
    "/open",
    status_code=201,
    response_model=ShiftOut,
    summary="Открытие смены (одиночная или с напарником)",
    description=(
        "Открывает смену продавца. Solo → split_ratio=100/0, с напарником → 50/50. "
        "Напарник выбирается из ACTIVE-продавцов того же филиала. Нельзя открыть "
        "вторую активную смену продавцу или магазину. Повторный одинаковый запрос "
        "идемпотентен (200)."
    ),
)
def open_shift(
    payload: ShiftOpenRequest,
    seller_id: str = Depends(get_seller_id),
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    table = shifts_table()
    partner = payload.partner_seller_id
    opener = payload.primary_seller_id
    if not opener and actor is not None:
        opener = actor.user_id
    if not opener and seller_id and seller_id != "anonymous":
        opener = seller_id
    if not opener:
        raise ProblemException(
            422,
            "Validation Error",
            "primary_seller_id (or authenticated opener) is required",
            errors=[{"loc": "body.primary_seller_id", "msg": "field required", "type": "value_error"}],
        )
    store_raw = payload.store_id.value if payload.store_id is not None else payload.branch_id
    if not store_raw and actor is not None and actor.branch_id:
        store_raw = actor.branch_id
    if not store_raw:
        raise ProblemException(
            422,
            "Validation Error",
            "store_id (or branch_id) is required",
            errors=[{"loc": "body.store_id", "msg": "field required", "type": "value_error"}],
        )
    if store_raw == "WAREHOUSE":
        raise ProblemException(422, "Validation Error", "Warehouse cannot open a shift")
    store_id = str(store_raw)
    _validate_shift_users(opener_id=opener, partner_id=partner, store_id=store_id)

    involved = {opener}
    if partner:
        involved.add(partner)

    open_shifts = [s for s in scan_shifts() if s.get("status") == OPEN_STATUS]

    # 1. Проверка магазина (идемпотентность или конфликт).
    store_open = next(
        (s for s in open_shifts if shift_store_id(s) == store_id),
        None,
    )
    if store_open is not None:
        same_request = (
            shift_opener_id(store_open) == opener
            and shift_partner_id(store_open) == partner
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
            f"Store {store_id} already has an open shift {store_open.get('shift_id')}",
        )

    # 2. Проверка, что ни у одного из продавцов нет открытой смены.
    for shift in open_shifts:
        shift_sellers = {
            shift_opener_id(shift),
            shift_partner_id(shift),
        } - {None}
        overlap = involved & shift_sellers
        if overlap:
            sellers = ", ".join(sorted(overlap))
            raise ProblemException(
                409,
                "Seller already has an active shift",
                (
                    f"Seller(s) {sellers} already have an open shift "
                    f"{shift.get('shift_id')} in store {shift_store_id(shift)}"
                ),
            )

    shift_id = str(uuid4())
    now = now_ms()
    item: dict[str, Any] = {
        "shift_id": shift_id,
        "store_id": store_id,
        "branch_id": store_id,
        "primary_seller_id": opener,
        "opener_id": opener,
        "distribution_mode": (
            DistributionMode.SPLIT_50_50.value if partner else DistributionMode.SOLO.value
        ),
        "split_ratio": "50/50" if partner else "100/0",
        "opened_at": now,
        "status": OPEN_STATUS,
        "snapshot_sales_total": Decimal("0"),
        "auto_closed": False,
        "last_activity": now,
    }
    if partner:
        item["partner_seller_id"] = partner
        item["partner_id"] = partner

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
        "Фиксирует closed_at, status=CLOSED и snapshot_sales_total. После закрытия "
        "можно открыть новую смену (одиночную или с другим напарником)."
    ),
)
def close_shift(
    shift_id: str,
    payload: ShiftCloseRequest | None = Body(default=None),
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    existing = get_shift(shift_id)
    if not existing:
        raise ProblemException(404, "Shift not found", f"Shift {shift_id} not found")
    if existing.get("status") == CLOSED_STATUS:
        raise ProblemException(409, "Shift is already closed", f"Shift {shift_id} is already closed")

    total = payload.snapshot_sales_total if payload is not None else None
    updated = close_shift_record(
        existing,
        closed_at=now_ms(),
        auto_closed=False,
        snapshot_total=total,
        close_reason="MANUAL",
    )
    if updated is None:
        raise ProblemException(409, "Shift is already closed", f"Shift {shift_id} is already closed")
    return CustomJSONResponse(content=to_shift_dict(updated))


@router.post(
    "/{shift_id}/report",
    summary="Сформировать отчёт за смену (автоматически закрывает смену)",
    description=(
        "Считает выручку смены из продаж, распределяет 50/50 между opener и partner "
        "(или 100% opener при одиночной смене), закрывает смену с auto_closed=true "
        "и уведомляет администраторов."
    ),
)
def generate_shift_report(shift_id: str) -> CustomJSONResponse:
    shift = get_shift(shift_id)
    if not shift:
        raise ProblemException(404, "Shift not found", f"Shift {shift_id} not found")
    total, sales = compute_shift_sales(shift_id)
    opener = shift_opener_id(shift)
    partner = shift_partner_id(shift)
    split_ratio = "50/50" if partner else "100/0"

    if shift.get("status") == OPEN_STATUS:
        updated = close_shift_record(
            shift,
            closed_at=now_ms(),
            auto_closed=True,
            snapshot_total=total,
            close_reason="REPORT_GENERATED",
        )
        if updated:
            shift = updated
            create_notification(
                notification_type="SHIFT_CLOSED_BY_REPORT",
                message=f"Смена {shift_id} закрыта после формирования отчёта.",
                shift_id=shift_id,
                store_id=shift_store_id(shift),
                extra={"auto_closed": True, "reason": "REPORT_GENERATED"},
            )

    # Имена — из денормализованных продаж (или legacy id).
    names: dict[str, str | None] = {}
    for sale in sales:
        if sale.get("seller_1_id"):
            names.setdefault(str(sale.get("seller_1_id")), sale.get("seller_1_name"))
        if sale.get("seller_2_id"):
            names.setdefault(str(sale.get("seller_2_id")), sale.get("seller_2_name"))
    shares = []
    if partner:
        half = (total / Decimal("2")).quantize(Decimal("0.01"))
        shares.append({
            "seller_id": opener,
            "seller_name": names.get(opener) or opener,
            "amount": half,
        })
        shares.append({
            "seller_id": partner,
            "seller_name": names.get(partner) or partner,
            "amount": half,
        })
    else:
        shares.append({
            "seller_id": opener,
            "seller_name": names.get(opener) or opener,
            "amount": total,
        })

    return CustomJSONResponse(
        content={
            "shift": to_shift_dict(shift),
            "total_sales": total,
            "split_ratio": split_ratio,
            "shares": shares,
            "sales_count": len(sales),
            "sales": sales,
        }
    )


@router.get(
    "/active/{store_id}",
    response_model=ShiftOut,
    summary="Текущая (открытая) смена магазина",
    description="Используется POS-терминалом для определения, кому записывать продажу.",
)
def get_active_shift(
    store_id: str,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = shifts_table()
    response = table.query(
        IndexName=ACTIVE_INDEX,
        KeyConditionExpression="store_id = :store AND #status = :open",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":store": store_id,
            ":open": OPEN_STATUS,
        },
    )
    items = response.get("Items", [])
    if not items:
        raise ProblemException(
            404,
            "No active shift",
            f"There is no open shift for store {store_id}",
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
    from_ms = int(dt_from.timestamp() * 1000) if dt_from else None
    to_ms = int(dt_to.timestamp() * 1000) if dt_to else None

    filtered: list[tuple[int, dict[str, Any]]] = []
    for shift in scan_shifts():
        if seller_id and seller_id not in (
            shift_opener_id(shift),
            shift_partner_id(shift),
        ):
            continue
        opened_ms = value_to_ms(shift.get("opened_at"))
        if opened_ms is None:
            continue
        if from_ms is not None and opened_ms < from_ms:
            continue
        if to_ms is not None and opened_ms > to_ms:
            continue
        filtered.append((opened_ms, shift))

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


@router.get("/{shift_id}/report", include_in_schema=False)
def generate_shift_report_get(shift_id: str) -> CustomJSONResponse:
    return generate_shift_report(shift_id)


@router.get("/{shift_id}", summary="Карточка смены по shift_id")
def read_shift(shift_id: str) -> CustomJSONResponse:
    shift = get_shift(shift_id)
    if not shift:
        raise ProblemException(404, "Shift not found", f"Shift {shift_id} not found")
    return CustomJSONResponse(content=to_shift_dict(shift))


def _run_auto_close(now_ms_override: int | None) -> CustomJSONResponse:
    closed = auto_close_stale_shifts(now_override_ms=now_ms_override)
    return CustomJSONResponse(
        content={
            "closed_count": len(closed),
            "closed": [to_shift_dict(item) for item in closed],
        }
    )


@router.post(
    "/auto-close/run",
    summary="Запустить проверку автозакрытия смен (3 часа бездействия)",
    description="Тот же воркер, что запускается по таймеру каждые 5 минут.",
)
def run_auto_close(
    now_ms_override: int | None = Query(default=None, description="Для тестов: подменить текущее время (epoch ms)"),
) -> CustomJSONResponse:
    return _run_auto_close(now_ms_override)


@router.get("/auto-close/run", include_in_schema=False)
def run_auto_close_get(
    now_ms_override: int | None = Query(default=None),
) -> CustomJSONResponse:
    return _run_auto_close(now_ms_override)


@router.post("/auto-close", include_in_schema=False)
def run_auto_close_alias(
    now_ms_override: int | None = Query(default=None),
) -> CustomJSONResponse:
    return _run_auto_close(now_ms_override)


@router.get("/auto-close", include_in_schema=False)
def run_auto_close_alias_get(
    now_ms_override: int | None = Query(default=None),
) -> CustomJSONResponse:
    return _run_auto_close(now_ms_override)
