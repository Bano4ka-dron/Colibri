"""Жизненный цикл фотографий товара, списание и удаление с очисткой диска.

Мутирующие ручки используют mock-auth ``X-Seller-ID`` (как и остальные
эндпоинты проекта). Ошибки — RFC 7807 через ``ProblemException``.
"""

from __future__ import annotations

import logging

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, File, UploadFile

from ..auth import AuthUser, require_admin
from ..config import get_settings
from ..converters import now_iso, to_admin_product_dict
from ..db import products_table
from ..deps import get_seller_id
from ..errors import ProblemException
from ..schemas import (
    PhotoListResponse,
    PhotoOrderRequest,
    PhotoOut,
    ProductOut,
    WriteOffRequest,
)
from ..serialization import CustomJSONResponse
from ..services import photo_storage
from ..services.photo_storage import PhotoStorageError
from .products import _is_conditional_failed, _validate_path_sku

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/products", tags=["photos"])


def _get_product_or_404(table, sku: str) -> dict:
    item = table.get_item(Key={"sku": sku}).get("Item")
    if not item:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")
    return item


def _photo_items(sku: str, images: list[str] | None) -> list[PhotoOut]:
    """Преобразует список URL из DynamoDB в описание фото для API."""

    items: list[PhotoOut] = []
    for index, url in enumerate(list(images or [])):
        filename = photo_storage.filename_from_url(str(url))
        items.append(
            PhotoOut(
                filename=filename,
                url=str(url),
                size=photo_storage.file_size(sku, filename),
                is_main=(index == 0),
            )
        )
    return items


def _photo_payload(sku: str, images: list[str] | None) -> dict:
    items = _photo_items(sku, images)
    return {
        "sku": sku,
        "items": [item.model_dump() for item in items],
        "total": len(items),
    }


def _storage_problem(exc: PhotoStorageError) -> ProblemException:
    return ProblemException(exc.status_code, exc.title, exc.detail)


@router.post(
    "/{sku:path}/photos",
    status_code=201,
    response_model=PhotoListResponse,
    summary="Загрузка фотографий товара",
    description=(
        "Загружает 1–10 фотографий (multipart/form-data, поле `files`). "
        "Реальный формат проверяется Pillow: допустимы JPEG, PNG и WebP; "
        "EXIF-ориентация применяется, метаданные EXIF/GPS вырезаются. "
        "Файлы сохраняются в `uploads/{sku}/` под серверными именами "
        "`{NN}-{uuid}.{ext}`; список `images` в DynamoDB обновляется атомарно "
        "(ConditionExpression на лимит фото). При ошибке записи в БД только что "
        "созданные файлы удаляются. Коды: 201, 404 (нет SKU), 409 (лимит фото), "
        "413 (файл больше MAX_PHOTO_SIZE_MB), 415 (неверный тип), 422 (битый SKU)."
    ),
)
async def upload_photos(
    sku: str,
    files: list[UploadFile] = File(..., description="1–10 файлов JPEG/PNG/WebP в поле files"),
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    settings = get_settings()
    table = products_table()
    item = _get_product_or_404(table, sku)

    existing_images = [str(url) for url in (item.get("images") or [])]
    max_photos = settings.max_photos_per_product
    if not files:
        raise ProblemException(
            422,
            "Validation Error",
            "At least one file is required in the 'files' field",
        )
    if len(files) > max_photos or len(existing_images) + len(files) > max_photos:
        raise ProblemException(
            409,
            "Photo limit exceeded",
            (
                f"Product {sku} can have at most {max_photos} photos "
                f"(already stored: {len(existing_images)}, uploading: {len(files)})"
            ),
        )

    max_bytes = settings.max_photo_size_mb * 1024 * 1024
    new_filenames: list[str] = []
    new_urls: list[str] = []

    try:
        for upload in files:
            # Читаем не больше max_bytes + 1 байт, чтобы отличить превышение лимита.
            data = await upload.read(max_bytes + 1)
            filename = photo_storage.save_photo_bytes(
                sku,
                data,
                existing_urls=existing_images + new_urls,
            )
            new_filenames.append(filename)
            new_urls.append(photo_storage.photo_url(sku, filename))

        try:
            response = table.update_item(
                Key={"sku": sku},
                UpdateExpression=(
                    "SET images = list_append(if_not_exists(images, :empty), :new), "
                    "updated_at = :now"
                ),
                # size(images) + n <= max  <=>  size(images) <= max - n
                # (в ConditionExpression DynamoDB нет арифметических операторов).
                ConditionExpression=(
                    "attribute_exists(sku) AND "
                    "(attribute_not_exists(images) OR size(images) <= :remaining)"
                ),
                ExpressionAttributeValues={
                    ":empty": [],
                    ":new": new_urls,
                    ":remaining": max_photos - len(new_urls),
                    ":now": now_iso(),
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if _is_conditional_failed(exc):
                fresh = table.get_item(Key={"sku": sku}).get("Item")
                if not fresh:
                    raise ProblemException(
                        404, "Product not found", f"Product with SKU {sku} not found"
                    ) from exc
                raise ProblemException(
                    409,
                    "Photo limit exceeded",
                    (
                        f"Product {sku} can have at most {max_photos} photos "
                        "(limit reached during concurrent upload)"
                    ),
                ) from exc
            raise
    except PhotoStorageError as exc:
        # Компенсация: при ошибке на любом шаге не оставляем файлы-сироты.
        photo_storage.remove_files(sku, new_filenames)
        raise _storage_problem(exc) from exc
    except Exception:
        # Включая ошибку DynamoDB после записи файлов — удаляем только новые файлы.
        photo_storage.remove_files(sku, new_filenames)
        raise

    attributes = response.get("Attributes", {})
    return CustomJSONResponse(
        content=_photo_payload(sku, attributes.get("images", [])),
        status_code=201,
    )


@router.get(
    "/{sku:path}/photos",
    response_model=PhotoListResponse,
    summary="Список фотографий товара",
    description=(
        "Возвращает фотографии товара в порядке показа: `filename`, `url`, "
        "`size` (байты), `is_main` (первое фото — главное). 404 — нет товара, 422 — битый SKU."
    ),
)
def list_photos(
    sku: str,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    item = _get_product_or_404(products_table(), sku)
    return CustomJSONResponse(content=_photo_payload(sku, item.get("images") or []))


@router.patch(
    "/{sku:path}/photos/order",
    response_model=PhotoListResponse,
    summary="Порядок фотографий (первая становится главной)",
    description=(
        "Тело `{\"filenames\": [...]}` должно содержать ровно тот же состав имён, "
        "что хранится в товаре (без дублей). Первое имя становится главным фото. "
        "Список заменяется атомарно с проверкой, что он не изменился параллельно. "
        "422 — состав не совпадает с БД, 404 — нет товара, 409 — параллельное изменение."
    ),
)
def reorder_photos(
    sku: str,
    payload: PhotoOrderRequest,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    table = products_table()

    for _attempt in range(3):
        item = _get_product_or_404(table, sku)
        images = [str(url) for url in (item.get("images") or [])]
        by_name = {photo_storage.filename_from_url(url): url for url in images}

        names = list(payload.filenames)
        if (
            len(names) != len(set(names))
            or len(names) != len(images)
            or set(names) != set(by_name)
        ):
            raise ProblemException(
                422,
                "Validation Error",
                "filenames must contain exactly the current product photos (same set, no duplicates)",
                errors=[
                    {
                        "loc": "body.filenames",
                        "msg": "Composition of filenames does not match stored images",
                        "type": "value_error",
                    }
                ],
            )

        new_images = [by_name[name] for name in names]
        condition_parts = ["attribute_exists(sku)", "size(#img) = :cnt"]
        values: dict[str, object] = {
            ":cnt": len(images),
            ":new": new_images,
            ":now": now_iso(),
        }
        for index, old_url in enumerate(images):
            condition_parts.append(f"#img[{index}] = :old{index}")
            values[f":old{index}"] = old_url

        try:
            response = table.update_item(
                Key={"sku": sku},
                UpdateExpression="SET #img = :new, updated_at = :now",
                ConditionExpression=" AND ".join(condition_parts),
                ExpressionAttributeNames={"#img": "images"},
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if not _is_conditional_failed(exc):
                raise
            continue

        updated = response.get("Attributes", {}).get("images", [])
        return CustomJSONResponse(content=_photo_payload(sku, updated))

    raise ProblemException(
        409,
        "Product was modified concurrently",
        f"Photos of {sku} changed concurrently; retry the request",
    )


@router.delete(
    "/{sku:path}/photos/{filename}",
    response_model=PhotoListResponse,
    summary="Удаление одного фото",
    description=(
        "Атомарно убирает фото из `images` (ConditionExpression проверяет элемент "
        "списка) и удаляет файл с диска. Если файла на диске уже нет — пишется "
        "warning, ответ всё равно 200 (идемпотентность). 404 — нет товара или фото, "
        "422 — битый SKU или имя файла."
    ),
)
def delete_photo(
    sku: str,
    filename: str,
    seller_id: str = Depends(get_seller_id),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    try:
        filename = photo_storage.validate_filename(filename)
    except PhotoStorageError as exc:
        raise _storage_problem(exc) from exc

    table = products_table()
    remaining: list[str] | None = None

    for _attempt in range(3):
        item = _get_product_or_404(table, sku)
        images = [str(url) for url in (item.get("images") or [])]
        index = next(
            (i for i, url in enumerate(images) if photo_storage.filename_from_url(url) == filename),
            None,
        )
        if index is None:
            raise ProblemException(
                404,
                "Photo not found",
                f"Photo {filename} not found for product {sku}",
            )
        target_url = images[index]
        try:
            response = table.update_item(
                Key={"sku": sku},
                UpdateExpression=f"REMOVE images[{index}] SET updated_at = :now",
                # Доступ к images[index] за пределами списка даёт false, поэтому
                # дополнительная проверка длины не нужна.
                ConditionExpression=f"attribute_exists(sku) AND images[{index}] = :url",
                ExpressionAttributeValues={":url": target_url, ":now": now_iso()},
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if not _is_conditional_failed(exc):
                raise
            # Список изменился параллельно — перечитываем и ищем фото заново.
            continue
        remaining = [str(url) for url in (response.get("Attributes", {}).get("images") or [])]
        break

    if remaining is None:
        raise ProblemException(
            409,
            "Product was modified concurrently",
            f"Photos of {sku} changed concurrently; retry the request",
        )

    # Файл удаляем только после успешного обновления БД; отсутствие файла — не ошибка.
    photo_storage.delete_photo_file(sku, filename)
    return CustomJSONResponse(content=_photo_payload(sku, remaining))


@router.post(
    "/{sku:path}/write-off",
    response_model=ProductOut,
    summary="Списание товара",
    description=(
        "Переводит товар в `WRITTEN_OFF` с причиной и временем списания "
        "(атомарный UpdateItem с условием текущего статуса), очищает `images` и "
        "удаляет все файлы из папки SKU; сама папка остаётся пустой. "
        "Списанный товар не виден в `/api/v1/catalog`, но виден в `/api/v1/admin/products`. "
        "409 — товар уже списан или продан; 404 — нет товара; 422 — битый SKU/пустая причина."
    ),
)
def write_off_product(
    sku: str,
    payload: WriteOffRequest,
    actor: AuthUser = Depends(require_admin),
) -> CustomJSONResponse:
    sku = _validate_path_sku(sku)
    table = products_table()
    now = now_iso()

    try:
        response = table.update_item(
            Key={"sku": sku},
            UpdateExpression=(
                "SET #status = :written, write_off_reason = :reason, "
                "write_off_at = :now, updated_at = :now, images = :empty"
            ),
            ConditionExpression=(
                "attribute_exists(sku) AND #status <> :written AND #status <> :sold"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":written": "WRITTEN_OFF",
                ":sold": "SOLD",
                ":reason": payload.reason,
                ":empty": [],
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
            "Product cannot be written off",
            (
                f"Product {sku} cannot be written off from status "
                f"{existing.get('status')} (already written off or sold)"
            ),
        ) from exc

    # Сначала БД (выше), затем диск: удаляем только файлы, папка остаётся пустой.
    # Ошибки удаления отдельных файлов логируются внутри сервиса и не роняют запрос.
    photo_storage.clear_sku_folder(sku)
    return CustomJSONResponse(content=to_admin_product_dict(response["Attributes"]))
