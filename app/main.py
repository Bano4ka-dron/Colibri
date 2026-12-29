"""Точка входа FastAPI: COLIBRI backend MVP Stage 1."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .errors import register_exception_handlers
from .routers import catalog, photos, products, shifts
from .serialization import CustomJSONResponse
from .services.photo_storage import uploads_root

BASE_DIR = Path(__file__).resolve().parent.parent
INDEX_FILE = BASE_DIR / "index.html"

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "MVP Stage 1: каталог товаров (CRUD + подтверждение ИИ-черновиков) и смены продавцов. "
        "DynamoDB, mock-auth через заголовок `X-Seller-ID`. Ошибки — в формате RFC 7807."
    ),
    default_response_class=CustomJSONResponse,
)

# CORS: разрешаем file:// (Origin: null), localhost и любые источники для MVP.
# allow_credentials=False обязателен при allow_origins=["*"].
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|null)$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Location", "Idempotent-Replayed"],
)

register_exception_handlers(app)

class UploadsStaticFiles(StaticFiles):
    """Read-only раздача ``/uploads`` из ``UPLOADS_ROOT``.

    Каталог берётся из настроек при каждом запросе (а не один раз при импорте
    приложения), поэтому ``UPLOADS_ROOT`` можно менять в тестах и окружении.
    """

    def __init__(self) -> None:
        super().__init__(directory=None, check_dir=False)

    def get_directories(self, directory=None, packages=None):  # type: ignore[override]
        root = uploads_root()
        root.mkdir(parents=True, exist_ok=True)
        return [root]

    def lookup_path(self, path: str):  # type: ignore[override]
        self.all_directories = self.get_directories()
        return super().lookup_path(path)


app.include_router(catalog.router)
app.include_router(products.router)
app.include_router(photos.router)
app.include_router(shifts.router)
# Фото товаров: /uploads/{sku}/{filename} (read-only, без листинга каталогов).
app.mount("/uploads", UploadsStaticFiles(), name="uploads")


@app.get("/health", tags=["system"], summary="Проверка живости API")
def health() -> dict[str, str]:
    return {"status": "ok", "version": settings.app_version}


@app.get("/", include_in_schema=False)
def serve_index():
    """Отдаёт index.html, чтобы витрину можно было открыть с того же localhost:8000."""

    if INDEX_FILE.exists():
        return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8")
    return CustomJSONResponse(
        content={
            "name": settings.app_name,
            "docs": "/docs",
            "message": "index.html не найден рядом с приложением",
        }
    )
