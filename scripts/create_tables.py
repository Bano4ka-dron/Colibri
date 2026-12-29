"""Создание таблиц colibri_products и colibri_shifts с GSI в DynamoDB.

Запуск:
    python scripts/create_tables.py

Скрипт идемпотентен: если таблица уже существует — она не пересоздаётся.
Если задан DYNAMODB_ENDPOINT_URL (DynamoDB Local в docker compose),
скрипт ждёт готовности DynamoDB до 60 секунд.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import get_dynamodb_client  # noqa: E402

PRODUCTS_INDEX = "status_location_index"
SHIFTS_INDEX = "active_shifts_index"


def _table_exists(client, table_name: str) -> bool:
    try:
        client.describe_table(TableName=table_name)
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return False
        raise


def wait_for_dynamodb(client, timeout: int = 60) -> None:
    """Ждёт, пока DynamoDB (Local) начнёт отвечать."""

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            client.list_tables(Limit=1)
            return
        except (BotoCoreError, ClientError) as exc:
            last_error = exc
            print("Ожидание DynamoDB...")
            time.sleep(1.0)
    raise RuntimeError(f"DynamoDB не стала доступна за {timeout} с: {last_error}")


def wait_for_indexes_active(client, table_name: str, timeout: int = 60) -> None:
    """Ждёт, пока все GSI таблицы перейдут в статус ACTIVE."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        description = client.describe_table(TableName=table_name)["Table"]
        indexes = description.get("GlobalSecondaryIndexes", [])
        if all(index.get("IndexStatus") == "ACTIVE" for index in indexes):
            return
        time.sleep(0.5)
    raise RuntimeError(f"Индексы таблицы {table_name} не стали ACTIVE за {timeout} с")


def create_tables(client=None, wait: bool = False) -> list[str]:
    """Создаёт таблицы и GSI. Возвращает список созданных таблиц."""

    settings = get_settings()
    client = client or get_dynamodb_client()
    if wait:
        wait_for_dynamodb(client)

    created: list[str] = []

    if not _table_exists(client, settings.products_table):
        client.create_table(
            TableName=settings.products_table,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "sku", "AttributeType": "S"},
                {"AttributeName": "status", "AttributeType": "S"},
                {"AttributeName": "location", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "sku", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": PRODUCTS_INDEX,
                    "KeySchema": [
                        {"AttributeName": "status", "KeyType": "HASH"},
                        {"AttributeName": "location", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        client.get_waiter("table_exists").wait(TableName=settings.products_table)
        wait_for_indexes_active(client, settings.products_table)
        created.append(settings.products_table)

    if not _table_exists(client, settings.shifts_table):
        client.create_table(
            TableName=settings.shifts_table,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "shift_id", "AttributeType": "S"},
                {"AttributeName": "store_id", "AttributeType": "S"},
                {"AttributeName": "status", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "shift_id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": SHIFTS_INDEX,
                    "KeySchema": [
                        {"AttributeName": "store_id", "KeyType": "HASH"},
                        {"AttributeName": "status", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        client.get_waiter("table_exists").wait(TableName=settings.shifts_table)
        wait_for_indexes_active(client, settings.shifts_table)
        created.append(settings.shifts_table)

    return created


def main() -> None:
    settings = get_settings()
    created = create_tables(wait=bool(settings.dynamodb_endpoint_url))
    if created:
        print("Созданы таблицы: " + ", ".join(created))
    else:
        print("Таблицы уже существуют — ничего не создано.")
    print(f"  {settings.products_table}: PK sku, GSI {PRODUCTS_INDEX} (status, location)")
    print(f"  {settings.shifts_table}: PK shift_id, GSI {SHIFTS_INDEX} (store_id, status)")


if __name__ == "__main__":
    main()
