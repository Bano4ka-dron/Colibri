"""Сверка фотографий на диске с DynamoDB: удаление файлов-сирот.

Сиротой считается файл в ``uploads/{sku}/``, который не упоминается
в списке ``images`` товара из DynamoDB (включая папки несуществующих SKU).
Пустые папки не удаляются. Ссылки в БД без файла на диске только выводятся
в отчёт (запись в БД скрипт не меняет).

Запуск:
    python scripts/cleanup_photos.py            # удалить сирот
    python scripts/cleanup_photos.py --dry-run  # только показать, что будет удалено
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import products_table  # noqa: E402
from app.services import photo_storage  # noqa: E402


def db_photo_names() -> dict[str, set[str]]:
    """Карта SKU -> множество имён файлов из поля ``images`` в DynamoDB."""

    table = products_table()
    result: dict[str, set[str]] = {}
    scan_kwargs: dict = {}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get("Items", []):
            sku = str(item.get("sku", ""))
            if not sku:
                continue
            names = {
                photo_storage.filename_from_url(str(url))
                for url in (item.get("images") or [])
            }
            result[sku] = names
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return result


def cleanup_orphans(dry_run: bool = False, log=print) -> dict[str, int]:
    """Удаляет файлы, не привязанные к товарам. Возвращает статистику."""

    referenced = db_photo_names()
    stats = {
        "checked_files": 0,
        "orphans_found": 0,
        "deleted": 0,
        "missing_files": 0,
    }

    for directory in photo_storage.iter_sku_dirs():
        sku = directory.name
        expected = referenced.get(sku, set())
        for file_path in photo_storage.iter_sku_files(directory):
            stats["checked_files"] += 1
            if file_path.name in expected:
                continue
            stats["orphans_found"] += 1
            prefix = "[dry-run] " if dry_run else ""
            log(f"{prefix}Сирота: uploads/{sku}/{file_path.name}")
            if not dry_run:
                try:
                    file_path.unlink()
                    stats["deleted"] += 1
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    log(f"  не удалось удалить: {exc}")

    # Ссылки в БД, для которых нет файла на диске — только отчёт.
    for sku, names in sorted(referenced.items()):
        for name in sorted(names):
            if not photo_storage.photo_exists(sku, name):
                stats["missing_files"] += 1
                log(f"Нет файла для ссылки в БД: uploads/{sku}/{name}")

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Удаление файлов-сирот в uploads/ (сверка с DynamoDB)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать сирот, ничего не удалять",
    )
    args = parser.parse_args()

    stats = cleanup_orphans(dry_run=args.dry_run)
    mode = "DRY-RUN" if args.dry_run else "CLEANUP"
    print(
        f"[{mode}] Проверено файлов: {stats['checked_files']}, "
        f"сирот найдено: {stats['orphans_found']}, удалено: {stats['deleted']}, "
        f"ссылок в БД без файла: {stats['missing_files']}"
    )


if __name__ == "__main__":
    main()
