"""Миграция фотографий из старого хранилища ``media/products/`` в ``uploads/``.

Что делает скрипт:

1. Переносит файлы ``media/products/{sku}/*`` в ``uploads/{sku}/`` (папка SKU
   создаётся, существующие файлы не перезаписываются).
2. В DynamoDB переписывает URL в ``images``: ``/media/products/`` -> ``/uploads/``
   (атомарный ``UpdateItem`` с ``ConditionExpression`` на текущий список).
3. Сверяет количество: все старые файлы должны оказаться в ``uploads/``, а в БД
   не должно остаться старых URL. Только после успеха пустые старые папки
   ``media/products/{sku}``, ``media/products`` и ``media`` удаляются (``rmdir``,
   без ``shutil.rmtree``).
4. При ошибке/конфликте старые папки остаются; скрипт можно запускать повторно
   (идемпотентен: уже перенесённые файлы и обновлённые URL пропускаются).

Запуск:
    python scripts/migrate_media_to_uploads.py --dry-run   # только показать план
    python scripts/migrate_media_to_uploads.py             # выполнить миграцию
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from botocore.exceptions import ClientError  # noqa: E402

from app.db import products_table  # noqa: E402
from app.services import photo_storage  # noqa: E402

OLD_PREFIX = photo_storage.LEGACY_MEDIA_URL_PREFIX  # "/media/products/"
NEW_PREFIX = photo_storage.URL_PREFIX + "/"  # "/uploads/"
DEFAULT_OLD_MEDIA_ROOT = ROOT / "media"


def _is_conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _iter_old_files(old_products: Path) -> dict[str, list[Path]]:
    """Карта SKU -> список файлов в старых папках ``media/products/{sku}``."""

    result: dict[str, list[Path]] = {}
    if not old_products.is_dir():
        return result
    for entry in sorted(old_products.iterdir()):
        if not entry.is_dir():
            continue
        files = sorted(p for p in entry.iterdir() if p.is_file())
        if files:
            result[entry.name] = files
    return result


def _scan_products() -> list[dict]:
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
    return items


def _rewrite_url(url: str) -> str:
    value = str(url)
    if value.startswith(OLD_PREFIX):
        return NEW_PREFIX + value[len(OLD_PREFIX) :]
    return value


def _count_old_db_urls() -> int:
    """Сколько URL со старым префиксом ``/media/products/`` осталось в БД."""

    total = 0
    for item in _scan_products():
        for url in item.get("images") or []:
            if str(url).startswith(OLD_PREFIX):
                total += 1
    return total


def _rewrite_db_urls(dry_run: bool, log) -> tuple[int, int, int]:
    """Переписывает URL в ``images``. Возвращает ``(товаров, URL, ошибок)``."""

    table = products_table()
    updated = 0
    rewritten = 0
    errors = 0

    candidates = [
        str(item.get("sku", ""))
        for item in _scan_products()
        if any(str(url).startswith(OLD_PREFIX) for url in (item.get("images") or []))
    ]

    for sku in candidates:
        if dry_run:
            current = table.get_item(Key={"sku": sku}).get("Item") or {}
            images = [str(url) for url in (current.get("images") or [])]
            changed = sum(1 for url in images if url.startswith(OLD_PREFIX))
            if changed:
                updated += 1
                rewritten += changed
                log(f"[dry-run] Обновить URL в {sku}: {changed} шт. ({OLD_PREFIX} -> {NEW_PREFIX})")
            continue

        done = False
        for _attempt in range(3):
            current = table.get_item(Key={"sku": sku}).get("Item")
            if not current:
                # Товар удалили параллельно — обновлять нечего.
                done = True
                break
            images = [str(url) for url in (current.get("images") or [])]
            target = [_rewrite_url(url) for url in images]
            if target == images:
                done = True
                break

            condition = ["attribute_exists(sku)", "size(#img) = :cnt"]
            values: dict[str, object] = {":cnt": len(images), ":new": target}
            for index, old_url in enumerate(images):
                condition.append(f"#img[{index}] = :old{index}")
                values[f":old{index}"] = old_url

            try:
                table.update_item(
                    Key={"sku": sku},
                    UpdateExpression="SET #img = :new",
                    ConditionExpression=" AND ".join(condition),
                    ExpressionAttributeNames={"#img": "images"},
                    ExpressionAttributeValues=values,
                )
            except ClientError as exc:
                if _is_conditional_failed(exc):
                    continue
                errors += 1
                log(f"Ошибка обновления URL в {sku}: {exc}")
                done = True
                break

            changed = sum(1 for old_url, new_url in zip(images, target) if old_url != new_url)
            updated += 1
            rewritten += changed
            log(f"Обновлены URL в {sku}: {changed} шт. ({OLD_PREFIX} -> {NEW_PREFIX})")
            done = True
            break

        if not done:
            errors += 1
            log(f"Не удалось обновить URL в {sku}: список images изменился параллельно (3 попытки)")

    return updated, rewritten, errors


def _remove_old_folders(old_root: Path) -> int:
    """Удаляет только пустые старые папки (rmdir). Возвращает число папок SKU."""

    removed = 0
    products_dir = old_root / "products"
    if not products_dir.is_dir():
        return 0
    for entry in sorted(products_dir.iterdir()):
        if not entry.is_dir():
            continue
        try:
            entry.rmdir()
            removed += 1
        except OSError:
            # Папка не пуста (остались конфликтные/неперенесённые файлы) — не трогаем.
            pass
    for directory in (products_dir, old_root):
        try:
            directory.rmdir()
        except OSError:
            pass
    return removed


def migrate_media_to_uploads(
    old_media_root: Path | str | None = None,
    dry_run: bool = False,
    log=print,
) -> dict[str, int]:
    """Переносит фото из ``media/products/{sku}/`` в ``uploads/{sku}/``.

    ``old_media_root`` — старый корень ``media`` (по умолчанию ``./media`` рядом
    с ``index.html``). Новый корень берётся из ``UPLOADS_ROOT`` (сервис
    ``photo_storage``). Возвращает статистику.
    """

    old_root = (
        Path(old_media_root).resolve() if old_media_root is not None else DEFAULT_OLD_MEDIA_ROOT
    )
    stats = {
        "files_found": 0,
        "moved": 0,
        "already_in_uploads": 0,
        "conflicts": 0,
        "products_updated": 0,
        "urls_rewritten": 0,
        "old_sku_folders_removed": 0,
        "errors": 0,
        "db_old_urls_remaining": 0,
    }
    old_products = old_root / "products"
    old_files = _iter_old_files(old_products)
    stats["files_found"] = sum(len(files) for files in old_files.values())
    prefix = "[dry-run] " if dry_run else ""

    # 1. Файлы: media/products/{sku}/* -> uploads/{sku}/
    for sku, files in old_files.items():
        try:
            dest_dir = photo_storage.ensure_sku_dir(sku)
        except (OSError, ValueError) as exc:
            stats["errors"] += 1
            log(f"Пропуск SKU {sku}: не удалось подготовить uploads/{sku}: {exc}")
            continue

        for src in files:
            name = src.name
            if not photo_storage.FILENAME_RE.fullmatch(name):
                stats["errors"] += 1
                log(f"Пропуск файла с несерверным именем: {src}")
                continue

            dest = dest_dir / name
            if dest.exists():
                try:
                    same = (
                        dest.is_file()
                        and dest.stat().st_size == src.stat().st_size
                        and dest.read_bytes() == src.read_bytes()
                    )
                except OSError:
                    same = False
                if same:
                    stats["already_in_uploads"] += 1
                    log(f"{prefix}Уже есть в uploads/{sku}/{name} — старую копию удалить")
                    if not dry_run:
                        try:
                            src.unlink()
                        except OSError as exc:
                            stats["errors"] += 1
                            log(f"  не удалось удалить старую копию: {exc}")
                else:
                    stats["conflicts"] += 1
                    log(
                        f"Конфликт: uploads/{sku}/{name} уже существует с другим "
                        "содержимым — файл не тронут"
                    )
                continue

            log(f"{prefix}Перенос: media/products/{sku}/{name} -> uploads/{sku}/{name}")
            if dry_run:
                continue
            try:
                src.replace(dest)
            except OSError:
                try:
                    shutil.move(str(src), str(dest))
                except OSError as exc:
                    stats["errors"] += 1
                    log(f"  не удалось перенести: {exc}")
                    continue
            stats["moved"] += 1

    # 2. URL в DynamoDB: /media/products/ -> /uploads/
    updated, rewritten, errors = _rewrite_db_urls(dry_run, log)
    stats["products_updated"] = updated
    stats["urls_rewritten"] = rewritten
    stats["errors"] += errors

    # 3. Сверка: старые файлы на месте? старые URL в БД остались?
    stats["db_old_urls_remaining"] = _count_old_db_urls()
    unmoved = [path for files in old_files.values() for path in files if path.exists()]

    if dry_run:
        log("[dry-run] Файлы, старые папки и DynamoDB не изменялись.")
        return stats

    # 4. Старые папки удаляем только после полного успеха.
    if stats["conflicts"] == 0 and not unmoved and stats["db_old_urls_remaining"] == 0 and stats["errors"] == 0:
        stats["old_sku_folders_removed"] = _remove_old_folders(old_root)
    else:
        log(
            "Старые папки media/ не удалены: не все файлы перенесены или не все URL "
            "обновлены — устраните причину и запустите миграцию повторно."
        )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Миграция фото: media/products/{sku}/ -> uploads/{sku}/ и URL "
            "/media/products/ -> /uploads/ в DynamoDB"
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать план, ничего не менять",
    )
    parser.add_argument(
        "--media-root",
        default=None,
        help="Старый корень media (по умолчанию ./media рядом с index.html)",
    )
    args = parser.parse_args()

    stats = migrate_media_to_uploads(
        old_media_root=args.media_root,
        dry_run=args.dry_run,
    )
    mode = "DRY-RUN" if args.dry_run else "MIGRATION"
    print(
        f"[{mode}] Найдено файлов: {stats['files_found']}, перенесено: {stats['moved']}, "
        f"уже в uploads: {stats['already_in_uploads']}, конфликтов: {stats['conflicts']}, "
        f"обновлено товаров: {stats['products_updated']}, URL переписано: {stats['urls_rewritten']}, "
        f"удалено старых папок SKU: {stats['old_sku_folders_removed']}, "
        f"ошибок: {stats['errors']}, осталось старых URL в БД: {stats['db_old_urls_remaining']}"
    )


if __name__ == "__main__":
    main()
