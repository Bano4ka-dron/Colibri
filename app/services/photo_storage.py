"""Хранение фотографий товаров на локальном диске.

Вся работа с файловой системой собрана в этом модуле:

* корень — ``UPLOADS_ROOT`` (по умолчанию ``uploads`` в корне проекта рядом
  с ``index.html``), фотографии лежат в ``uploads/{sku}/``;
* URL фото — ``/uploads/{sku}/{filename}``;
* имя файла генерирует только сервер: ``{NN}-{uuid4.hex[:8]}.{ext}``;
* оригинальное имя файла и Content-Type клиента не используются;
* перед сохранением Pillow проверяет реальный формат (JPEG/PNG/WebP),
  применяет EXIF-ориентацию и полностью вырезает EXIF/GPS;
* удаление папки SKU сводится к удалению только файлов внутри неё:
  сама папка остаётся пустой (``shutil.rmtree`` не используется).
"""

from __future__ import annotations

import io
import logging
import re
import uuid
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageOps, UnidentifiedImageError

from ..config import get_settings

logger = logging.getLogger(__name__)

# Формат Pillow -> расширение файла. Допустимы только эти типы.
ALLOWED_FORMATS: dict[str, str] = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
}
ALLOWED_EXTENSIONS = frozenset(ALLOWED_FORMATS.values())

# Имена, которые генерирует сервер: 01-ab12cd34.jpg и т.п.
FILENAME_RE = re.compile(r"^\d{2,}-[0-9a-f]{8}\.(?:jpg|png|webp)$")
_SEQ_RE = re.compile(r"^(\d+)-")

# Корень проекта (рядом с index.html) — относительно него резолвится UPLOADS_ROOT.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
URL_PREFIX = "/uploads"

# Прежнее хранилище (до перехода на uploads/) — нужно только миграции.
LEGACY_MEDIA_URL_PREFIX = "/media/products/"


class PhotoStorageError(Exception):
    """Ошибка хранения фото с HTTP-статусом для роутера."""

    def __init__(self, status_code: int, title: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.title = title
        self.detail = detail


class PhotoTooLargeError(PhotoStorageError):
    def __init__(self, detail: str) -> None:
        super().__init__(413, "Photo too large", detail)


class UnsupportedPhotoError(PhotoStorageError):
    def __init__(self, detail: str) -> None:
        super().__init__(415, "Unsupported media type", detail)


class InvalidPhotoNameError(PhotoStorageError):
    def __init__(self, detail: str) -> None:
        super().__init__(422, "Validation Error", detail)


# ─────────────────────────── Пути ───────────────────────────

def uploads_root() -> Path:
    """Абсолютный путь к корню загрузок (``UPLOADS_ROOT``).

    Относительное значение (по умолчанию ``uploads``) резолвится от корня
    проекта рядом с ``index.html``, а не от текущей рабочей директории.
    """

    raw = Path(get_settings().uploads_root)
    if not raw.is_absolute():
        raw = PROJECT_ROOT / raw
    return raw.resolve()


def sku_dir(sku: str) -> Path:
    """Папка SKU (``uploads/{sku}``) с защитой от path traversal.

    SKU уже проверяется regex в Pydantic, но путь всё равно собирается через
    ``pathlib`` и проверяется ``resolve().is_relative_to(uploads_root)``.
    """

    if not isinstance(sku, str) or not sku or "/" in sku or "\\" in sku or ".." in sku:
        raise ValueError("Invalid SKU for uploads path")

    root = uploads_root().resolve()
    path = (root / sku).resolve()
    if path == root or path.parent != root or not path.is_relative_to(root):
        raise ValueError("SKU path escapes uploads root")
    return path


def ensure_sku_dir(sku: str) -> Path:
    """Создаёт папку SKU (``mkdir(parents=True, exist_ok=True)``) и возвращает её."""

    path = sku_dir(sku)
    path.mkdir(parents=True, exist_ok=True)
    return path


def photo_url(sku: str, filename: str) -> str:
    """Относительный URL фото ``/uploads/{sku}/{filename}`` для DynamoDB и StaticFiles."""

    return f"{URL_PREFIX}/{sku}/{filename}"


def filename_from_url(url: str) -> str:
    """Имя файла из относительного URL ``/uploads/{sku}/{filename}``."""

    return str(url or "").rstrip("/").rsplit("/", 1)[-1]


def validate_filename(filename: str) -> str:
    """Проверяет, что имя файла имеет серверный формат (без слэшей и ``..``)."""

    if (
        not isinstance(filename, str)
        or not FILENAME_RE.fullmatch(filename)
        or "/" in filename
        or "\\" in filename
        or ".." in filename
    ):
        raise InvalidPhotoNameError(
            "Invalid photo filename: expected '{NN}-{8 hex}.{jpg|png|webp}'"
        )
    return filename


def photo_path(sku: str, filename: str) -> Path:
    """Полный путь к файлу фото с проверкой, что он внутри папки SKU."""

    validate_filename(filename)
    directory = sku_dir(sku)
    path = (directory / filename).resolve()
    if path.parent != directory.resolve() or not path.is_relative_to(uploads_root()):
        raise InvalidPhotoNameError("Photo path escapes product uploads folder")
    return path


# ─────────────────────────── Обработка изображения ───────────────────────────

def process_image_bytes(data: bytes) -> tuple[bytes, str]:
    """Проверяет и перекодирует изображение.

    Возвращает ``(bytes, ext)``. Размер проверяется по фактическим байтам,
    реальный тип — через Pillow (``Image.open`` + ``verify``), а не по
    расширению/Content-Type. EXIF-ориентация применяется, все метаданные
    (EXIF, GPS, комментарии) вырезаются пересозданием чистого изображения.
    """

    settings = get_settings()
    max_bytes = settings.max_photo_size_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise PhotoTooLargeError(
            f"File size {len(data)} bytes exceeds limit of {settings.max_photo_size_mb} MB"
        )
    if not data:
        raise UnsupportedPhotoError("File is empty and is not a valid image")

    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            probe.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise UnsupportedPhotoError("File is not a valid JPEG/PNG/WebP image") from exc
    except Image.DecompressionBombError as exc:
        raise UnsupportedPhotoError("Image is too large to process") from exc

    if fmt not in ALLOWED_FORMATS:
        raise UnsupportedPhotoError(
            f"Unsupported image format {fmt!r}; allowed formats: JPEG, PNG, WebP"
        )

    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            # Применяем EXIF-ориентацию (поворот телефона) до пересоздания картинки.
            img = ImageOps.exif_transpose(img)
            if fmt == "JPEG":
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
            elif fmt == "PNG":
                if img.mode == "P":
                    img = img.convert("RGBA")
            else:  # WEBP
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
            # Новое изображение без info/exif: метаданные не переносятся.
            clean = Image.new(img.mode, img.size)
            clean.paste(img)
            out = io.BytesIO()
            if fmt == "JPEG":
                clean.save(out, format="JPEG", quality=90, optimize=True)
            elif fmt == "PNG":
                clean.save(out, format="PNG", optimize=True)
            else:
                clean.save(out, format="WEBP", quality=90)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise UnsupportedPhotoError("Failed to decode image") from exc
    except Image.DecompressionBombError as exc:
        raise UnsupportedPhotoError("Image is too large to process") from exc

    return out.getvalue(), ALLOWED_FORMATS[fmt]


def _next_number(directory: Path, extra_names: Iterable[str] = ()) -> int:
    """Следующий порядковый номер NN для имени файла в папке SKU."""

    used = 0
    names: set[str] = set(extra_names)
    try:
        if directory.exists():
            names.update(entry.name for entry in directory.iterdir() if entry.is_file())
    except OSError:
        logger.exception("Не удалось прочитать содержимое папки %s", directory)
    for name in names:
        match = _SEQ_RE.match(name)
        if match:
            used = max(used, int(match.group(1)))
    return used + 1


def save_photo_bytes(
    sku: str,
    data: bytes,
    *,
    existing_urls: Iterable[str] = (),
) -> str:
    """Проверяет, обрабатывает и сохраняет одно фото. Возвращает имя файла.

    Папка SKU создаётся при необходимости; существующие файлы не трогаются.
    При любой ошибке после создания файла он удаляется (сирот не остаётся).
    """

    processed, ext = process_image_bytes(data)

    directory = ensure_sku_dir(sku)
    extra_names = [filename_from_url(url) for url in existing_urls]
    number = _next_number(directory, extra_names)
    filename = f"{number:02d}-{uuid.uuid4().hex[:8]}.{ext}"
    dest = photo_path(sku, filename)

    # final path check: файл обязан лежать внутри uploads/{sku}
    if not dest.resolve().is_relative_to(uploads_root()):
        raise ValueError("Photo path escapes UPLOADS_ROOT")

    try:
        dest.write_bytes(processed)
    except OSError:
        logger.exception("Не удалось записать фото %s для SKU %s", filename, sku)
        _unlink_quietly(dest)
        raise
    return filename


# ─────────────────────────── Удаление ───────────────────────────

def _unlink_quietly(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        logger.exception("Не удалось удалить файл %s", path)
        return False


def remove_files(sku: str, filenames: Iterable[str]) -> int:
    """Удаляет перечисленные файлы фото (используется для компенсации и очистки)."""

    removed = 0
    for filename in filenames:
        try:
            path = photo_path(sku, filename)
        except (PhotoStorageError, ValueError):
            logger.warning("Пропущено недопустимое имя файла %r для SKU %s", filename, sku)
            continue
        if _unlink_quietly(path):
            removed += 1
    return removed


def delete_photo_file(sku: str, filename: str) -> bool:
    """Удаляет один файл фото. ``False`` — файла уже не было (пишется warning)."""

    path = photo_path(sku, filename)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        logger.warning("Файл фото %s для SKU %s уже отсутствует на диске", filename, sku)
        return False
    except OSError:
        logger.exception("Не удалось удалить файл фото %s для SKU %s", filename, sku)
        return False


def clear_sku_folder(sku: str) -> int:
    """Удаляет только файлы внутри ``uploads/{sku}/``.

    Папка гарантированно существует и остаётся пустой. ``shutil.rmtree`` не
    используется; ошибки удаления отдельных файлов логируются и не роняют
    запрос. Возвращает число удалённых файлов.
    """

    try:
        directory = ensure_sku_dir(sku)
    except (OSError, ValueError):
        logger.exception("Не удалось подготовить папку SKU %s для очистки", sku)
        return 0

    removed = 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        logger.exception("Не удалось прочитать папку %s", directory)
        return 0

    for entry in entries:
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
                removed += 1
            # Вложенные папки не ожидаются; rmtree не используем.
        except OSError:
            logger.exception("Не удалось удалить файл %s", entry)
    return removed


def file_size(sku: str, filename: str) -> int:
    """Размер файла на диске в байтах; 0, если файла нет."""

    try:
        path = photo_path(sku, filename)
        return path.stat().st_size
    except (OSError, PhotoStorageError, ValueError):
        return 0


def photo_exists(sku: str, filename: str) -> bool:
    try:
        return photo_path(sku, filename).is_file()
    except (PhotoStorageError, ValueError):
        return False


def iter_sku_dirs() -> list[Path]:
    """Папки SKU внутри ``uploads/`` (для cleanup_photos.py и миграции)."""

    root = uploads_root()
    if not root.exists():
        return []
    return sorted(entry for entry in root.iterdir() if entry.is_dir())


def iter_sku_files(directory: Path) -> list[Path]:
    """Файлы внутри папки SKU (без рекурсии и без удаления самой папки)."""

    try:
        return sorted(entry for entry in directory.iterdir() if entry.is_file() or entry.is_symlink())
    except OSError:
        logger.exception("Не удалось прочитать папку %s", directory)
        return []
