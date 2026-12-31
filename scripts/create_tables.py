"""Создание всех таблиц COLIBRI в DynamoDB (LocalStack / DynamoDB Local / moto).

Таблицы:
  colibri_products, colibri_shifts, colibri_users, colibri_sales,
  colibri_discount_approvals, colibri_sale_drafts, colibri_login_attempts (TTL 300 c),
  colibri_notifications, colibri_category_rules.

Запуск:
    python scripts/create_tables.py

Скрипт идемпотентен: существующие таблицы не пересоздаются.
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
    """Ждёт, пока DynamoDB (LocalStack/Local) начнёт отвечать."""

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
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        description = client.describe_table(TableName=table_name)["Table"]
        indexes = description.get("GlobalSecondaryIndexes", [])
        if all(index.get("IndexStatus") == "ACTIVE" for index in indexes):
            return
        time.sleep(0.5)
    raise RuntimeError(f"Индексы таблицы {table_name} не стали ACTIVE за {timeout} с")


def _create_simple(client, table_name: str, pk: str, pk_type: str = "S") -> None:
    if _table_exists(client, table_name):
        return
    client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": pk, "AttributeType": pk_type}],
        KeySchema=[{"AttributeName": pk, "KeyType": "HASH"}],
    )
    client.get_waiter("table_exists").wait(TableName=table_name)


def _enable_ttl(client, table_name: str, attribute: str = "ttl") -> None:
    try:
        client.update_time_to_live(
            TableName=table_name,
            TimeToLiveSpecification={"Enabled": True, "AttributeName": attribute},
        )
    except ClientError as exc:
        # Если TTL уже включён с тем же атрибутом — не ошибка.
        code = exc.response.get("Error", {}).get("Code", "")
        if code not in ("ValidationException", "ResourceInUseException"):
            raise


def create_tables(client=None, wait: bool = False) -> list[str]:
    """Создаёт все таблицы и GSI. Возвращает список созданных таблиц."""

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

    simple_tables: list[tuple[str, str, str]] = [
        (settings.users_table, "user_id", "S"),
        (settings.approvals_table, "approval_id", "S"),
        (settings.sale_drafts_table, "sale_draft_id", "S"),
        (settings.login_attempts_table, "attempt_key", "S"),
        (settings.notifications_table, "notification_id", "S"),
        (settings.category_rules_table, "category", "S"),
    ]
    for table_name, pk, pk_type in simple_tables:
        if not _table_exists(client, table_name):
            _create_simple(client, table_name, pk, pk_type)
            created.append(table_name)

    # Нативный TTL DynamoDB для login_attempts (300 секунд), без cron-очистки.
    if _table_exists(client, settings.login_attempts_table):
        _enable_ttl(client, settings.login_attempts_table, "ttl")

    # Продажи: PK sale_id (S), SK timestamp (N) — как в ТЗ.
    if not _table_exists(client, settings.sales_table):
        client.create_table(
            TableName=settings.sales_table,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "sale_id", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
            ],
            KeySchema=[
                {"AttributeName": "sale_id", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
        )
        client.get_waiter("table_exists").wait(TableName=settings.sales_table)
        created.append(settings.sales_table)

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
    print(f"  {settings.users_table}: PK user_id")
    print(f"  {settings.sales_table}: PK sale_id, SK timestamp")
    print(f"  {settings.approvals_table}: PK approval_id")
    print(f"  {settings.sale_drafts_table}: PK sale_draft_id")
    print(f"  {settings.login_attempts_table}: PK attempt_key, TTL=ttl (300 c)")
    print(f"  {settings.notifications_table}: PK notification_id")
    print(f"  {settings.category_rules_table}: PK category")


if __name__ == "__main__":
    main()
