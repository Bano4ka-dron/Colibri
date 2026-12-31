"""Отчёты по продажам/сотрудникам (денормализованные имена, без JOIN)."""

from __future__ import annotations

from fastapi import APIRouter, Query

from ..schemas import CategoryRuleRequest
from ..db import category_rules_table
from ..serialization import CustomJSONResponse, normalize
from ..services.reports import build_sales_report

router = APIRouter(prefix="/api/v1/reports", tags=["reports"])


@router.get("/sales", summary="Отчёт по продажам за период")
def sales_report(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    branch_id: str | None = Query(default=None),
    seller_id: str | None = Query(default=None),
    sku: str | None = Query(default=None),
    shift_id: str | None = Query(default=None),
) -> CustomJSONResponse:
    report = build_sales_report(
        date_from=date_from,
        date_to=date_to,
        branch_id=branch_id,
        seller_id=seller_id,
        sku=sku,
        shift_id=shift_id,
    )
    return CustomJSONResponse(content=normalize(report))


@router.get("/employees", summary="Выручка по сотрудникам за период (без расчёта зарплаты)")
def employees_report(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    branch_id: str | None = Query(default=None),
) -> CustomJSONResponse:
    report = build_sales_report(date_from=date_from, date_to=date_to, branch_id=branch_id)
    return CustomJSONResponse(
        content={
            "period": {"date_from": date_from, "date_to": date_to},
            "employees": normalize(report["by_seller"]),
            "totals": normalize(report["totals"]),
        }
    )


rules_router = APIRouter(prefix="/api/v1/category-rules", tags=["category-rules"])


@rules_router.get("", summary="Правила скидок/маржи по категориям")
def list_rules() -> CustomJSONResponse:
    response = category_rules_table().scan()
    items = normalize(response.get("Items", []))
    return CustomJSONResponse(content={"items": items, "total": len(items)})


@rules_router.put("/{category}", summary="Установить правило категории (макс. скидка / мин. маржа)")
def put_rule(category: str, payload: CategoryRuleRequest) -> CustomJSONResponse:
    item = {
        "category": category,
        "max_discount_pct": payload.max_discount_pct,
        "min_margin_pct": payload.min_margin_pct,
    }
    from ..converters import sanitize_for_dynamo

    category_rules_table().put_item(Item=sanitize_for_dynamo(item))
    return CustomJSONResponse(content=normalize(item))
