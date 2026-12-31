"""Эндпоинты управления товарами (создание, редактирование, подтверждение)."""

from __future__ import annotations

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Query

from ..converters import now_iso, product_item_from_model, to_admin_product_dict
from ..db import products_table
from ..deps import get_seller_id
from ..errors import ProblemException
from ..auth import AuthUser, require_manager
from ..schemas import (
    ProductCreate,
    ProductDeletedResponse,
    ProductOut,
    ProductReplace,
    ProductStatus,
    RepriceRequest,
    validate_sku,
)
from ..serialization import CustomJSONResponse
from ..services import photo_storage

router = APIRouter(prefix="/api/v1/products", tags=["products"])


def _is_conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _validate_path_sku(sku: str) -> str:
    try:
        return validate_sku(sku)
    except ValueError as exc:
        raise ProblemException(
            422,
            "Validation Error",
            "Invalid SKU in path",
            errors=[{"loc": "path.sku", "msg": str(exc), "type": "value_error"}],
        ) from exc


@router.post(
    "",
    status_code=201,
    response_model=ProductOut,
    summary="Создание товара",
    description=(
        "Создаёт карточку товара. Если `is_ai_draft=true` (товар создан ИИ), "
        "статус принудительно становится `DRAFT`. Поле `images` при создании "
        "игнорируется (список фото пуст): фотографии добавляются только через "
        "`POST /api/v1/products/{sku}/photos`."
    ),
)
def create_product(
    payload: ProductCreate,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    table = products_table()
    now = now_iso()
    item = product_item_from_model(payload)
    item["sku"] = payload.sku
    # Фото управляются только фото-эндпоинтами: значение images из тела игнорируем.
    item["images"] = []
    item["created_at"] = now
    item["updated_at"] = now
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(sku)")
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409,
                "Product already exists",
                f"Product with SKU {payload.sku} already exists",
            ) from exc
        raise
    return CustomJSONResponse(
        content=to_admin_product_dict(item),
        status_code=201,
        headers={"Location": f"/api/v1/products/{payload.sku}"},
    )


@router.put(
    "/{sku}",
    response_model=ProductOut,
    summary="Редактирование товара (полная замена карточки)",
    description=(
        "Полностью заменяет поля карточки. Поле `images` из тела запроса "
        "игнорируется — текущий список фотографий сохраняется (управляется "
        "только эндпоинтами `/photos`). Атрибуты списания "
        "(`write_off_reason`, `write_off_at`) сохраняются, только если товар "
        "остаётся в статусе `WRITTEN_OFF`."
    ),
)
def replace_product(
    sku: str,
    payload: ProductReplace,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    if payload.sku is not None and payload.sku != sku:
        raise ProblemException(
            422,
            "Validation Error",
            "SKU in request body does not match SKU in path",
            errors=[
                {
                    "loc": "body.sku",
                    "msg": f"Body SKU {payload.sku} must equal path SKU {sku}",
                    "type": "value_error",
                }
            ],
        )

    table = products_table()
    existing = table.get_item(Key={"sku": sku}).get("Item")
    if not existing:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")

    item = product_item_from_model(payload)
    item["sku"] = sku
    # PUT не трогает images: поле управляется только фото-эндпоинтами.
    item["images"] = list(existing.get("images") or [])
    if payload.status == ProductStatus.WRITTEN_OFF:
        for attr in ("write_off_reason", "write_off_at"):
            if attr in existing:
                item[attr] = existing[attr]
    item["created_at"] = existing.get("created_at", now_iso())
    item["updated_at"] = now_iso()

    try:
        table.put_item(Item=item, ConditionExpression="attribute_exists(sku)")
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409,
                "Product was modified concurrently",
                f"Product with SKU {sku} no longer exists or was changed concurrently",
            ) from exc
        raise

    return CustomJSONResponse(content=to_admin_product_dict(item))


@router.patch(
    "/{sku}/confirm",
    response_model=ProductOut,
    summary="Подтверждение ИИ-черновика",
    description=(
        "Атомарно (ConditionExpression) меняет `is_ai_draft=false` и `status=AVAILABLE`. "
        "Если товар не является ИИ-черновиком — 409 Conflict."
    ),
)
def confirm_product(
    sku: str,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    table = products_table()
    now = now_iso()

    try:
        response = table.update_item(
            Key={"sku": sku},
            UpdateExpression=(
                "SET is_ai_draft = :false, #status = :available, updated_at = :now"
            ),
            ConditionExpression="attribute_exists(sku) AND is_ai_draft = :true",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":false": False,
                ":true": True,
                ":available": "AVAILABLE",
                ":now": now,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if not _is_conditional_failed(exc):
            raise
        existing = table.get_item(Key={"sku": sku}).get("Item")
        if not existing:
            raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found") from exc
        raise ProblemException(
            409,
            "Product is not an AI draft",
            (
                f"Product {sku} cannot be confirmed: is_ai_draft is not true "
                f"(current status: {existing.get('status')})"
            ),
        ) from exc

    return CustomJSONResponse(content=to_admin_product_dict(response["Attributes"]))


@router.delete(
    "/{sku}",
    response_model=ProductDeletedResponse,
    summary="Удаление товара",
    description=(
        "Удаляет карточку товара по SKU из DynamoDB, затем удаляет все файлы "
        "из `uploads/{sku}/` — сама папка остаётся пустой. "
        "Если товара нет — 404 Not Found; битый SKU — 422."
    ),
)
def delete_product(
    sku: str,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    table = products_table()
    try:
        table.delete_item(Key={"sku": sku}, ConditionExpression="attribute_exists(sku)")
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                404, "Product not found", f"Product with SKU {sku} not found"
            ) from exc
        raise
    # Сначала БД (выше), затем диск: только файлы, папка SKU остаётся пустой.
    photo_storage.clear_sku_folder(sku)
    return CustomJSONResponse(content={"sku": sku, "deleted": True})


@router.post(
    "/{sku}/reprice",
    response_model=ProductOut,
    summary="Переоценка возвращённого дефектного товара (MANAGER/ADMIN)",
    description=(
        "Снимает флаг requires_review, устанавливает новую цену и возвращает товар "
        "в продажу (status=AVAILABLE) после возврата с дефектом (REQUIRES_REPRICING)."
    ),
)
def reprice_product(
    sku: str,
    payload: RepriceRequest,
    actor: AuthUser = Depends(require_manager),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    table = products_table()
    existing = table.get_item(Key={"sku": sku}).get("Item")
    if not existing:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")

    now = now_iso()
    update_expr = (
        "SET price_out = :price_out, #status = :available, requires_review = :false, "
        "price_requires_review = :false, repriced_by = :by, repriced_at = :now, updated_at = :now"
    )
    values: dict = {
        ":price_out": payload.new_price_out,
        ":available": "AVAILABLE",
        ":false": False,
        ":by": actor.user_id,
        ":now": now,
    }
    if payload.new_price_in is not None:
        update_expr += ", price_in = :price_in"
        values[":price_in"] = payload.new_price_in
    if payload.comment:
        update_expr += ", reprice_comment = :comment"
        values[":comment"] = payload.comment
    response = table.update_item(
        Key={"sku": sku},
        UpdateExpression=update_expr,
        ConditionExpression="attribute_exists(sku)",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues=values,
        ReturnValues="ALL_NEW",
    )
    return CustomJSONResponse(content=to_admin_product_dict(response["Attributes"]))


@router.get(
    "/search",
    summary="Поиск товаров по артикулу/названию (для POS-поиска остатков)",
)
def search_products(
    query: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sku: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> CustomJSONResponse:
    text = (query or q or sku or "").strip().casefold()
    table = products_table()
    items = []
    kwargs: dict = {}
    while True:
        response = table.scan(**kwargs)
        for item in response.get("Items", []):
            if status and item.get("status") != status:
                continue
            if text and text not in str(item.get("sku", "")).casefold() and text not in str(item.get("name", "")).casefold():
                continue
            items.append(to_admin_product_dict(item))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return CustomJSONResponse(content={"items": items, "total": len(items)})


@router.get(
    "/{sku}",
    response_model=ProductOut,
    summary="Карточка товара по SKU (POS-подстановка из остатков)",
)
def get_product(sku: str) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    item = products_table().get_item(Key={"sku": sku}).get("Item")
    if not item:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")
    return CustomJSONResponse(content=to_admin_product_dict(item))
