"""Наполнение DynamoDB демо-товарами с фотографиями и тестовыми сменами.

Демо-товары нужны, чтобы галерея на витрине была видна сразу после
``docker compose up``: для трёх карточек Pillow генерирует простые
JPEG-заглушки, которые сохраняются через сервис ``photo_storage`` в
``uploads/{sku}/`` рядом с ``index.html``. Ранее записанные демо-товары старого сида при
запуске удаляются.

Запуск:
    python scripts/seed_data.py            # пересоздать демо-товары и смены
    python scripts/seed_data.py --if-empty # писать в каждую таблицу, только если она пуста

Скрипт идемпотентен: ключи товаров и смен фиксированные, папки демо-SKU
пересоздаются без накопления старых файлов.
"""

from __future__ import annotations

import argparse
import io
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.converters import sanitize_for_dynamo  # noqa: E402
from app.db import products_table, shifts_table  # noqa: E402
from app.services import photo_storage  # noqa: E402
from scripts.create_tables import create_tables  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Хвосты SKU (без префикса ГГММ), которые записывал прежний демо-сид.
# Нужны, чтобы при запуске убрать ранее созданные демо-товары из базы.
LEGACY_DEMO_SKU_TAILS = frozenset({
    "PNK-0001", "MJE-0001", "SDR-0001", "FRL-0001", "MXM-0001", "LJO-0001",
    "TWN-0001", "DKN-0001", "ARM-0001", "MKS-0001", "GSS-0001",
    "PNK-0002", "SDR-0002", "MJE-0002", "FRL-0002", "TWN-0002", "DKN-0002", "MXM-0002",
})

# Три демо-карточки для витрины. SKU: {ГГММ текущего месяца}-CLB-000{1..3}.
DEMO_PRODUCTS: list[dict] = [
    {
        "code": "CLB",
        "number": 1,
        "name": "Платье миди с драпировкой",
        "brand": "Pinko",
        "size": "S / 42",
        "condition": "NEW",
        "price_in": Decimal("4200"),
        "price_out": Decimal("8900"),
        "old_price": Decimal("21900"),
        "max_discount_pct": 15,
        "location": "STORE_1",
        "product_type": "dress",
        "hue": 335,
        "pattern": "dots",
        "categories": ["Женское", "Вечернее", "Новое поступление"],
        "description": (
            "Демо-карточка для проверки витрины и галереи фотографий. "
            "Платье миди с драпировкой, идеальное состояние, единственный экземпляр."
        ),
        "image_label": "DRESS",
        "colors": [(176, 52, 100), (120, 38, 84)],
    },
    {
        "code": "CLB",
        "number": 2,
        "name": "Сумка кросс-боди",
        "brand": "Maje",
        "size": "UNI",
        "condition": "NEW",
        "price_in": Decimal("5600"),
        "price_out": Decimal("11900"),
        "old_price": Decimal("26500"),
        "max_discount_pct": 10,
        "location": "STORE_2",
        "product_type": "bag",
        "hue": 28,
        "pattern": "lines",
        "categories": ["Сумки", "Женское"],
        "description": (
            "Демо-карточка для проверки витрины и галереи фотографий. "
            "Компактная сумка кросс-боди, идеальное состояние."
        ),
        "image_label": "BAG",
        "colors": [(190, 112, 48), (140, 78, 30)],
    },
    {
        "code": "CLB",
        "number": 3,
        "name": "Пальто шерстяное прямого кроя",
        "brand": "Sandro",
        "size": "M / 46",
        "condition": "NEW",
        "price_in": Decimal("7800"),
        "price_out": Decimal("15400"),
        "old_price": Decimal("32000"),
        "max_discount_pct": 20,
        "location": "WAREHOUSE",
        "product_type": "coat",
        "hue": 210,
        "pattern": "grid",
        "categories": ["Верхняя одежда", "Женское", "Новое поступление"],
        "description": (
            "Демо-карточка для проверки витрины и галереи фотографий. "
            "Пальто из шерсти прямого кроя, находится на складе — перевезём в магазин."
        ),
        "image_label": "COAT",
        "colors": [(52, 92, 156), (34, 62, 110)],
    },
]


def is_legacy_demo_sku(sku: str) -> bool:
    """True для SKU, которые создавал прежний демо-сид (ГГММ-ХВОСТ)."""

    parts = str(sku or "").split("-", 1)
    return len(parts) == 2 and parts[1] in LEGACY_DEMO_SKU_TAILS


def remove_legacy_demo_products() -> int:
    """Удаляет из таблицы товаров записи, созданные прежним демо-сидом."""

    table = products_table()
    removed = 0
    scan_kwargs: dict = {}
    while True:
        response = table.scan(**scan_kwargs)
        with table.batch_writer() as batch:
            for item in response.get("Items", []):
                if is_legacy_demo_sku(item.get("sku", "")):
                    batch.delete_item(Key={"sku": item["sku"]})
                    removed += 1
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return removed


def _render_demo_jpeg(label: str, brand: str, sku: str, base_color: tuple[int, int, int]) -> bytes:
    """Рисует простую JPEG-заглушку через Pillow (без внешних файлов)."""

    width, height = 640, 800
    red, green, blue = base_color
    image = Image.new("RGB", (width, height), base_color)
    draw = ImageDraw.Draw(image)

    # Вертикальный градиент к более светлому оттенку.
    for y in range(height):
        t = y / (height - 1)
        color = (
            int(red + (255 - red) * 0.38 * t),
            int(green + (255 - green) * 0.38 * t),
            int(blue + (255 - blue) * 0.38 * t),
        )
        draw.line([(0, y), (width, y)], fill=color)

    # Простые геометрические фигуры «витринного» фона.
    draw.ellipse((360, 90, 620, 350), outline=(255, 255, 255), width=10)
    draw.rectangle((60, 120, 260, 320), outline=(255, 255, 255), width=8)
    draw.polygon([(110, 560), (320, 380), (530, 560)], fill=(255, 255, 255, 60))

    font_big = ImageFont.load_default(size=56)
    font_small = ImageFont.load_default(size=24)
    draw.text((44, 44), "COLIBRI - DEMO PHOTO", font=font_small, fill=(255, 255, 255))
    draw.text((44, height - 190), label, font=font_big, fill=(255, 255, 255))
    draw.text((44, height - 112), f"{brand}  |  {sku}", font=font_small, fill=(255, 255, 255))
    draw.text((44, height - 70), "JPEG stub generated by Pillow", font=font_small, fill=(240, 240, 240))

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def build_products(now: datetime) -> list[dict]:
    """Создаёт 3 демо-товара и сохраняет для них JPEG-заглушки через сервис."""

    yymm = now.strftime("%y%m")
    iso = _iso(now)
    items: list[dict] = []

    for spec in DEMO_PRODUCTS:
        sku = f"{yymm}-{spec['code']}-{spec['number']:04d}"

        # Папка SKU пересоздаётся без накопления старых файлов (сама папка остаётся).
        photo_storage.clear_sku_folder(sku)
        images: list[str] = []
        total = len(spec["colors"])
        for index, color in enumerate(spec["colors"], start=1):
            data = _render_demo_jpeg(
                f"{spec['image_label']} {index}/{total}",
                spec["brand"],
                sku,
                color,
            )
            filename = photo_storage.save_photo_bytes(sku, data)
            images.append(photo_storage.photo_url(sku, filename))

        item = {
            "sku": sku,
            "name": spec["name"],
            "brand": spec["brand"],
            "size": spec["size"],
            "condition": spec["condition"],
            "price_in": spec["price_in"],
            "price_out": spec["price_out"],
            "max_discount_pct": spec["max_discount_pct"],
            "location": spec["location"],
            "status": "AVAILABLE",
            "is_ai_draft": False,
            "images": images,
            "old_price": spec["old_price"],
            "product_type": spec["product_type"],
            "hue": spec["hue"],
            "pattern": spec["pattern"],
            "categories": list(spec["categories"]),
            "description": spec["description"],
            "created_at": iso,
            "updated_at": iso,
        }
        items.append(sanitize_for_dynamo(item))

    return items


def build_shifts(now: datetime) -> list[dict]:
    def sh(
        shift_id: str,
        store_id: str,
        primary: str,
        partner: str | None,
        opened_at: datetime,
        closed_at: datetime | None,
        status: str,
        snapshot: str,
    ) -> dict:
        item: dict = {
            "shift_id": shift_id,
            "store_id": store_id,
            "primary_seller_id": primary,
            "distribution_mode": "SPLIT_50_50" if partner else "SOLO",
            "opened_at": _iso(opened_at),
            "status": status,
            "snapshot_sales_total": Decimal(snapshot),
        }
        if partner:
            item["partner_seller_id"] = partner
        if closed_at:
            item["closed_at"] = _iso(closed_at)
        return sanitize_for_dynamo(item)

    return [
        # Закрытая смена на двоих в Магазине 1
        sh(
            "6f1c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b",
            "STORE_1", "u_anna", "u_marta",
            now - timedelta(days=2, hours=6), now - timedelta(days=2),
            "CLOSED", "18400.50",
        ),
        # Закрытая соло-смена в Магазине 2
        sh(
            "7a2d2b3c-4d5e-4f6a-9b0c-1d2e3f4a5b6c",
            "STORE_2", "u_igor", None,
            now - timedelta(days=1, hours=8), now - timedelta(days=1, hours=1),
            "CLOSED", "9100",
        ),
        # Открытая смена на двоих в Магазине 1 (актуальна для /shifts/active/STORE_1)
        sh(
            "8b3e3c4d-5e6f-4a7b-8c1d-2e3f4a5b6c7d",
            "STORE_1", "u_anna", "u_marta",
            now - timedelta(hours=2), None,
            "OPEN", "0",
        ),
    ]


def seed(if_empty: bool = False) -> tuple[int, int]:
    """Удаляет прежние демо-товары, пишет демо-товары с фото и смены.

    Возвращает ``(товаров записано, смен записано)``. При ``if_empty=True``
    каждая таблица проверяется отдельно: демо-товары пишутся, только если
    таблица товаров пуста, смены — только если пуста таблица смен.
    """

    settings = get_settings()
    p_table = products_table()
    s_table = shifts_table()

    removed = remove_legacy_demo_products()
    if removed:
        print(f"Удалено устаревших демо-товаров: {removed} (из {settings.products_table})")

    write_products = True
    write_shifts = True
    if if_empty:
        write_products = not bool(p_table.scan(Limit=1).get("Items", []))
        write_shifts = not bool(s_table.scan(Limit=1).get("Items", []))
        if not write_products and not write_shifts:
            print("Таблицы уже содержат данные — сид пропущен (--if-empty).")
            return 0, 0

    now = datetime.now(timezone.utc)
    products = build_products(now) if write_products else []
    shifts = build_shifts(now) if write_shifts else []

    for item in products:
        p_table.put_item(Item=item)
    for item in shifts:
        s_table.put_item(Item=item)

    print(f"Записано товаров: {len(products)} (в {settings.products_table})")
    print(f"Записано смен: {len(shifts)} (в {settings.shifts_table})")
    return len(products), len(shifts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Наполнение DynamoDB демо-товарами с фото и тестовыми сменами COLIBRI"
    )
    parser.add_argument(
        "--if-empty",
        action="store_true",
        help="Писать демо-товары/смены только в пустые таблицы (проверяются отдельно)",
    )
    args = parser.parse_args()

    settings = get_settings()
    # На случай запуска сида без предварительного create_tables.py.
    create_tables(wait=bool(settings.dynamodb_endpoint_url))
    seed(if_empty=args.if_empty)


if __name__ == "__main__":
    main()
