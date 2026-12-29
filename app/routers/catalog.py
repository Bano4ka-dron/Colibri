"""Публичная витрина и админский список товаров."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Query

from ..converters import to_admin_product_dict, to_public_product_dict
from ..db import products_table
from ..deps import get_seller_id
from ..errors import ProblemException
from ..schemas import AdminProductsResponse, CatalogResponse, Location, ProductStatus
from ..serialization import CustomJSONResponse

router = APIRouter(prefix="/api/v1", tags=["catalog"])

_RANGE_RE = re.compile(
    r"^\s*(?P<lo>\d+(?:\.\d+)?)?\s*(?:-|\.\.)\s*(?P<hi>\d+(?:\.\d+)?)?\s*$"
)


def _parse_price_range(
    price_range: str | None,
    price_min: Decimal | None,
    price_max: Decimal | None,
) -> tuple[Decimal | None, Decimal | None]:
    lo: Decimal | None = None
    hi: Decimal | None = None

    if price_range is not None and price_range.strip() != "":
        match = _RANGE_RE.match(price_range)
        if not match or (match.group("lo") is None and match.group("hi") is None):
            raise ProblemException(
                422,
                "Validation Error",
                "price_range must look like '1000-5000', '1000-' or '-5000'",
                errors=[
                    {
                        "loc": "query.price_range",
                        "msg": "Invalid price_range format; expected MIN-MAX",
                        "type": "value_error",
                    }
                ],
            )
        try:
            if match.group("lo") is not None:
                lo = Decimal(match.group("lo"))
            if match.group("hi") is not None:
                hi = Decimal(match.group("hi"))
        except InvalidOperation as exc:  # pragma: no cover - regex already guards
            raise ProblemException(422, "Validation Error", "Invalid price_range value") from exc

    if price_min is not None:
        lo = price_min
    if price_max is not None:
        hi = price_max

    if lo is not None and hi is not None and lo > hi:
        raise ProblemException(
            422,
            "Validation Error",
            "Minimum price must not be greater than maximum price",
            errors=[
                {
                    "loc": "query.price_range",
                    "msg": "min price is greater than max price",
                    "type": "value_error",
                }
            ],
        )
    return lo, hi


@router.get(
    "/catalog",
    response_model=CatalogResponse,
    summary="Публичная витрина",
    description=(
        "Возвращает ТОЛЬКО товары со status=AVAILABLE и is_ai_draft=false. "
        "Входная цена (price_in) никогда не попадает в ответ. "
        "Фильтры: brand, size, location, price_range (формат '1000-5000'), "
        "а также price_min / price_max."
    ),
)
def get_catalog(
    brand: str | None = Query(default=None, description="Бренд (без учёта регистра)"),
    size: str | None = Query(default=None, description="Размер, например 'S / 42'"),
    location: Location | None = Query(default=None, description="STORE_1 | STORE_2 | WAREHOUSE"),
    price_range: str | None = Query(
        default=None,
        description="Диапазон цены продажи: '1000-5000', '1000-' или '-5000'",
        examples=["1000-10000"],
    ),
    price_min: Decimal | None = Query(default=None, ge=0),
    price_max: Decimal | None = Query(default=None, ge=0),
) -> CustomJSONResponse:
    lo, hi = _parse_price_range(price_range, price_min, price_max)

    table = products_table()
    query_kwargs: dict = {
        "IndexName": "status_location_index",
        "KeyConditionExpression": "#status = :available",
        "ExpressionAttributeNames": {"#status": "status"},
        "ExpressionAttributeValues": {":available": "AVAILABLE"},
    }
    if location is not None:
        query_kwargs["KeyConditionExpression"] += " AND location = :loc"
        query_kwargs["ExpressionAttributeValues"][":loc"] = location.value

    items: list[dict] = []
    while True:
        response = table.query(**query_kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        query_kwargs["ExclusiveStartKey"] = last_key

    brand_norm = brand.strip().casefold() if brand else None
    size_norm = size.strip() if size else None

    result: list[dict] = []
    for item in items:
        # Дублирующая проверка на случай нестандартных данных в таблице.
        if item.get("status") != "AVAILABLE":
            continue
        if item.get("is_ai_draft") is True:
            continue
        if brand_norm is not None and str(item.get("brand", "")).casefold() != brand_norm:
            continue
        if size_norm is not None and str(item.get("size", "")).strip() != size_norm:
            continue
        price_out = Decimal(str(item.get("price_out", "0")))
        if lo is not None and price_out < lo:
            continue
        if hi is not None and price_out > hi:
            continue
        result.append(to_public_product_dict(item))

    result.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    return CustomJSONResponse(content={"items": result, "total": len(result)})


@router.get(
    "/admin/products",
    response_model=AdminProductsResponse,
    summary="Админский список товаров",
    description=(
        "Возвращает все товары, включая черновики и ИИ-черновики. Включает price_in. "
        "Заголовок X-Seller-ID: mock-аутентификация сотрудника (MVP)."
    ),
)
def get_admin_products(
    status: ProductStatus | None = Query(default=None),
    location: Location | None = Query(default=None),
    brand: str | None = Query(default=None),
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = products_table()
    items: list[dict] = []
    scan_kwargs: dict = {}
    while True:
        response = table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key

    brand_norm = brand.strip().casefold() if brand else None
    result: list[dict] = []
    for item in items:
        if status is not None and item.get("status") != status.value:
            continue
        if location is not None and item.get("location") != location.value:
            continue
        if brand_norm is not None and str(item.get("brand", "")).casefold() != brand_norm:
            continue
        result.append(to_admin_product_dict(item))

    result.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    return CustomJSONResponse(content={"items": result, "total": len(result)})
