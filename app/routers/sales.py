"""POS-продажи, поиск чеков, возвраты."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from ..auth import AuthUser, resolve_auth
from ..db import sales_table
from ..errors import ProblemException
from ..schemas import ReturnCreateRequest, SaleCreateRequest
from ..serialization import CustomJSONResponse, normalize
from ..services.reports import aggregate_sales, parse_period
from ..services.sales_service import (
    find_sales,
    get_sale,
    prepare_sale,
    process_return,
)

router = APIRouter(prefix="/api/v1/sales", tags=["sales"])


@router.post(
    "",
    summary="Провести продажу (или создать PENDING_APPROVAL при скидке >10%)",
    description=(
        "Создаёт продажу через TransactWriteItems: атомарно переводит товар "
        "AVAILABLE→SOLD и пишет запись в colibri_sales с денормализованными "
        "ФИО продавцов. При скидке >10%, превышении лимита категории или "
        "нарушении min_margin продажа блокируется (202, PENDING_APPROVAL). "
        "Способы оплаты: CASH, CARD, MIXED, BARTER, PARTIAL, HONEST_WORD."
    ),
)
def create_sale(
    payload: SaleCreateRequest,
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    result = prepare_sale(payload, actor)
    status = result.get("status")
    if status == "PENDING_APPROVAL":
        return CustomJSONResponse(content=normalize(result), status_code=202)
    return CustomJSONResponse(content=normalize(result), status_code=201)


@router.get("", summary="Список продаж с фильтрами")
def list_sales(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    branch_id: str | None = Query(default=None),
    seller_id: str | None = Query(default=None),
    sku: str | None = Query(default=None),
    shift_id: str | None = Query(default=None),
) -> CustomJSONResponse:
    dt_from, dt_to = parse_period(date_from, date_to)
    sales = aggregate_sales(
        dt_from,
        dt_to,
        branch_id=branch_id,
        seller_id=seller_id,
        sku=sku,
        shift_id=shift_id,
    )["sales"]
    return CustomJSONResponse(content={"items": normalize(sales), "total": len(sales)})


@router.get("/search", summary="Поиск продаж/чека по номеру чека или артикулу")
def search_sales(
    query: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sale_id: str | None = Query(default=None),
    sku: str | None = Query(default=None),
) -> CustomJSONResponse:
    text = query or q or sale_id or sku or ""
    if not text.strip():
        raise ProblemException(422, "Validation Error", "query (receipt number or SKU) is required")
    matches = find_sales(text.strip())
    return CustomJSONResponse(content={"items": normalize(matches), "total": len(matches)})


@router.get("/{sale_id}", summary="Получить чек по sale_id")
def read_sale(sale_id: str) -> CustomJSONResponse:
    sale = get_sale(sale_id)
    if not sale:
        raise ProblemException(404, "Sale not found", f"Sale {sale_id} not found")
    return CustomJSONResponse(content=normalize(sale))


@router.post("/{sale_id}/return", summary="Оформить возврат по чеку")
def return_sale(
    sale_id: str,
    payload: ReturnCreateRequest | None = Body(default=None),
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    original = get_sale(sale_id)
    if not original:
        raise ProblemException(404, "Sale not found", f"Sale {sale_id} not found")
    payload = payload or ReturnCreateRequest()
    reason = payload.reason or payload.return_comment or payload.comment
    result = process_return(
        original,
        reason=reason,
        defect=payload.defect,
        refund_method=payload.refund_method,
        amount=payload.amount,
        actor=actor,
        shift_id=payload.shift_id,
    )
    return CustomJSONResponse(content=normalize(result), status_code=201)


@router.post("/returns", summary="Возврат по номеру чека или артикулу (алиас)")
def create_return(
    payload: ReturnCreateRequest,
    actor: AuthUser | None = Depends(resolve_auth),
) -> CustomJSONResponse:
    identifier = payload.sale_id or payload.receipt_number
    original: dict[str, Any] | None = get_sale(identifier) if identifier else None
    if not original and payload.sku:
        candidates = [
            s for s in find_sales(payload.sku) if not s.get("is_return") and not s.get("returned")
        ]
        if candidates:
            original = candidates[0]
    if not original:
        raise ProblemException(404, "Sale not found", "Original sale not found for return")
    reason = payload.reason or payload.return_comment or payload.comment
    result = process_return(
        original,
        reason=reason,
        defect=payload.defect,
        refund_method=payload.refund_method,
        amount=payload.amount,
        actor=actor,
        shift_id=payload.shift_id,
    )
    return CustomJSONResponse(content=normalize(result), status_code=201)
