"""Отчёты по продажам: только денормализованные имена из colibri_sales, без JOIN."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

from ..converters import value_to_ms
from ..errors import ProblemException
from .shifts_service import scan_sales


def parse_dt(value: str, *, end_of_day: bool = False) -> datetime:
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
            errors=[{"loc": "query.date", "msg": f"Invalid ISO 8601 value: {value}", "type": "value_error"}],
        ) from exc


def parse_period(date_from: str | None, date_to: str | None) -> tuple[int | None, int | None]:
    dt_from = parse_dt(date_from, end_of_day=False) if date_from else None
    dt_to = parse_dt(date_to, end_of_day=True) if date_to else None
    if dt_from and dt_to and dt_from > dt_to:
        raise ProblemException(
            422,
            "Validation Error",
            "date_from must not be later than date_to",
            errors=[{"loc": "query.date_from", "msg": "date_from > date_to", "type": "value_error"}],
        )
    return (
        int(dt_from.timestamp() * 1000) if dt_from else None,
        int(dt_to.timestamp() * 1000) if dt_to else None,
    )


def aggregate_sales(
    dt_from_ms: int | None = None,
    dt_to_ms: int | None = None,
    *,
    branch_id: str | None = None,
    seller_id: str | None = None,
    sku: str | None = None,
    shift_id: str | None = None,
) -> dict[str, Any]:
    sales: list[dict[str, Any]] = []
    for sale in scan_sales():
        ts = value_to_ms(sale.get("timestamp"))
        if ts is None:
            continue
        if dt_from_ms is not None and ts < dt_from_ms:
            continue
        if dt_to_ms is not None and ts > dt_to_ms:
            continue
        if branch_id and sale.get("branch_id") not in (None, branch_id) and sale.get("store_id") != branch_id:
            continue
        if seller_id and seller_id not in (sale.get("seller_1_id"), sale.get("seller_2_id")):
            continue
        if sku and sale.get("sku") != sku:
            continue
        if shift_id and sale.get("shift_id") != shift_id:
            continue
        sales.append(sale)
    sales.sort(key=lambda s: value_to_ms(s.get("timestamp")) or 0, reverse=True)
    return {"sales": sales}


def _share_amount(amount: Decimal, split_ratio: str) -> list[Decimal]:
    if split_ratio == "50/50":
        half = (amount / Decimal("2")).quantize(Decimal("0.01"))
        return [half, amount - half]
    return [amount, Decimal("0")]


def build_sales_report(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    branch_id: str | None = None,
    seller_id: str | None = None,
    sku: str | None = None,
    shift_id: str | None = None,
) -> dict[str, Any]:
    dt_from_ms, dt_to_ms = parse_period(date_from, date_to)
    sales = aggregate_sales(
        dt_from_ms,
        dt_to_ms,
        branch_id=branch_id,
        seller_id=seller_id,
        sku=sku,
        shift_id=shift_id,
    )["sales"]

    gross_sales = Decimal("0")
    returns_total = Decimal("0")
    net_total = Decimal("0")
    actual_total = Decimal("0")
    by_seller: dict[str, dict[str, Any]] = {}

    def _seller_bucket(sid: str | None, name: str | None) -> dict[str, Any] | None:
        if not sid:
            return None
        bucket = by_seller.setdefault(
            sid,
            {
                "seller_id": sid,
                "seller_name": name or sid,
                "sales_sum": Decimal("0"),
                "actual_received_sum": Decimal("0"),
                "sales_count": 0,
                "returns_count": 0,
            },
        )
        # Имя берём из денормализованной записи продажи (даже если сотрудник уволен).
        if name and not bucket.get("seller_name_from_sale"):
            bucket["seller_name"] = name
            bucket["seller_name_from_sale"] = True
        return bucket

    for sale in sales:
        amount = Decimal(str(sale.get("total_amount", 0)))
        actual = Decimal(str(sale.get("actual_received_amount", amount)))
        is_return = bool(sale.get("is_return", False))
        split_ratio = str(sale.get("split_ratio") or ("50/50" if sale.get("seller_2_id") else "100/0"))
        portions = _share_amount(amount, split_ratio)
        actual_portions = _share_amount(actual, split_ratio)

        if is_return:
            returns_total += amount
        else:
            gross_sales += amount
        net_total += amount
        actual_total += actual

        s1 = _seller_bucket(sale.get("seller_1_id"), sale.get("seller_1_name"))
        if s1 is not None:
            s1["sales_sum"] += portions[0]
            s1["actual_received_sum"] += actual_portions[0]
            if is_return:
                s1["returns_count"] += 1
            else:
                s1["sales_count"] += 1
        if split_ratio == "50/50":
            s2 = _seller_bucket(sale.get("seller_2_id"), sale.get("seller_2_name"))
            if s2 is not None:
                s2["sales_sum"] += portions[1]
                s2["actual_received_sum"] += actual_portions[1]
                if is_return:
                    s2["returns_count"] += 1
                else:
                    s2["sales_count"] += 1

    for bucket in by_seller.values():
        bucket.pop("seller_name_from_sale", None)

    return {
        "items": sales,
        "total": len(sales),
        "totals": {
            "sales_total": gross_sales,
            "returns_total": returns_total,
            "net_total": net_total,
            "actual_received_total": actual_total,
        },
        "by_seller": sorted(by_seller.values(), key=lambda b: str(b["seller_id"])),
    }
