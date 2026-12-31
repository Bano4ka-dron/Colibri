"""Наполнение DynamoDB демо-сменами для тестов API colibri_shifts.

Демо-смены создаются через вызов скрипта python scripts/seed_data.py.
Включённые в docker-compose.py автоматически создаваться не будут.

Запуск:
    python scripts/seed_data.py            # пересоздать демо-смены
    python scripts/seed_data.py --if-empty # писать, только если таблица пуста

Скрипт идемпотентен: ключи смен фиксированные. Демо-товары больше не создаются.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.converters import sanitize_for_dynamo  # noqa: E402
from app.db import products_table, shifts_table  # noqa: E402
from scripts.create_tables import create_tables  # noqa: E402

# Хвосты SKU (без префикса ГГММ), которые записывал прежний демо-сид.
# Нужны, чтобы при запуске убрать ранее созданные демо-товары из базы.
LEGACY_DEMO_SKU_TAILS = frozenset({
    "PNK-0001", "MJE-0001", "SDR-0001", "FRL-0001", "MXM-0001", "LJO-0001",
    "TWN-0001", "DKN-0001", "ARM-0001", "MKS-0001", "GSS-0001",
    "PNK-0002", "SDR-0002", "MJE-0002", "FRL-0002", "TWN-0002", "DKN-0002", "MXM-0002",
})


def is_legacy_demo_sku(sku: str) -> bool:
    """True для SKU, которые создавал прежний демо-сид (ГГММ-ХВОСТ)."""

    parts = str(sku or "").split("-", 1)
    return len(parts) == 2 and parts[1] in LEGACY_DEMO_SKU_TAILS


def remove_legacy_demo_products() -> int:
    """Удаляет из таблицы товары, созданные прежним демо-сидом."""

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


def _epoch_ms(dt: datetime) -> int:
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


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
        opened_ms = _epoch_ms(opened_at)
        closed_ms = _epoch_ms(closed_at) if closed_at else None
        item: dict = {
            "shift_id": shift_id,
            "store_id": store_id,
            "branch_id": store_id,
            "primary_seller_id": primary,
            "opener_id": primary,
            "distribution_mode": "SPLIT_50_50" if partner else "SOLO",
            "split_ratio": "50/50" if partner else "100/0",
            "opened_at": opened_ms,
            "status": status,
            "snapshot_sales_total": Decimal(snapshot),
            "auto_closed": False,
            "last_activity": closed_ms if closed_ms is not None else _epoch_ms(now),
        }
        if partner:
            item["partner_seller_id"] = partner
            item["partner_id"] = partner
        if closed_ms is not None:
            item["closed_at"] = closed_ms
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
    """Удаляет прежние демо-товары, пишет демо-смены.

    Возвращает ``(товаров удалено, смен записано)``. При ``if_empty=True``
    таблицы проверяются отдельно: демо-товары удаляются всегда (legacy),
    смены пишутся только если таблица пуста.
    """

    settings = get_settings()
    p_table = products_table()
    s_table = shifts_table()

    removed = remove_legacy_demo_products()
    print(f"Удалено устаревших демо-товаров: {removed} (из {settings.products_table})")

    write_shifts = True
    if if_empty:
        write_shifts = not bool(s_table.scan(Limit=1).get("Items", []))

    now = datetime.now(timezone.utc)
    shifts = build_shifts(now) if write_shifts else []

    for item in shifts:
        s_table.put_item(Item=item)

    print(f"Записано смен: {len(shifts)} (в {settings.shifts_table})")
    return 0, len(shifts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Наполнение DynamoDB демо-сменами colibri_shifts"
    )
    parser.add_argument(
        "--if-empty",
        action="store_true",
        help="Писать демо-смены только в пустую таблицу (проверяется отдельно)",
    )
    args = parser.parse_args()

    settings = get_settings()
    # На случай запуска сида без предварительного create_tables.py.
    create_tables(wait=bool(settings.dynamodb_endpoint_url))
    seed(if_empty=args.if_empty)


if __name__ == "__main__":
    main()
