"""Точка входа FastAPI: COLIBRI backend Stage 03 (HR, POS, возвраты, отчёты)."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .db import get_dynamodb_client
from .errors import register_exception_handlers
from .routers import (
    approvals,
    auth,
    catalog,
    notifications,
    photos,
    products,
    reports,
    sales,
    shifts,
    users,
)
from .serialization import CustomJSONResponse
from .services.photo_storage import uploads_root
from .services.shifts_service import auto_close_stale_shifts, touch_shift

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
INDEX_FILE = BASE_DIR / "index.html"

settings = get_settings()

_SHIFT_PATH_RE = re.compile(r"/api/v1/shifts/([^/]+)(?:/|$)")


async def _auto_close_loop() -> None:
    """Background worker: проверка автозакрытия смен каждые 5 минут (настраиваемо)."""

    interval = max(1, get_settings().auto_close_interval_seconds)
    while True:
        await asyncio.sleep(interval)
        try:
            closed = await asyncio.to_thread(auto_close_stale_shifts)
            if closed:
                logger.info("Auto-closed shifts: %s", [c.get("shift_id") for c in closed])
        except asyncio.CancelledError:  # pragma: no cover
            raise
        except Exception as exc:  # pragma: no cover
            logger.warning("Auto-close worker error: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task: asyncio.Task | None = None
    if get_settings().auto_close_enabled:
        task = asyncio.create_task(_auto_close_loop())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Stage 03: HR (найм/увольнение, PIN bcrypt, блокировка 3 попытки/TTL), "
        "POS-продажи (смены соло/50/50, автозакрытие 3ч, согласование скидок, "
        "способы оплаты), возвраты (RETURNED / REQUIRES_REPRICING), отчёты по "
        "денормализованным данным. DynamoDB (LocalStack/DynamoDB Local). "
        "Ошибки — RFC 7807."
    ),
    default_response_class=CustomJSONResponse,
    lifespan=lifespan,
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


@app.middleware("http")
async def update_shift_activity(request: Request, call_next):
    """last_activity обновляется при ЛЮБОМ API-запросе, содержащем shift_id."""

    shift_id: str | None = None
    match = _SHIFT_PATH_RE.search(request.url.path)
    if match:
        candidate = match.group(1)
        if candidate not in ("open", "active", "history", "auto-close", "auto_close", "report"):
            shift_id = candidate
    if not shift_id:
        shift_id = request.query_params.get("shift_id") or request.headers.get("X-Shift-ID")
    if shift_id and request.url.path.startswith("/api/"):
        try:
            await asyncio.to_thread(touch_shift, shift_id)
        except Exception:  # pragma: no cover
            pass
    return await call_next(request)


register_exception_handlers(app)


class UploadsStaticFiles(StaticFiles):
    """Read-only раздача ``/uploads`` из ``UPLOADS_ROOT``."""

    def __init__(self) -> None:
        super().__init__(directory=None, check_dir=False)

    def get_directories(self, directory=None, packages=None):  # type: ignore[override]
        root = uploads_root()
        root.mkdir(parents=True, exist_ok=True)
        return [root]

    def lookup_path(self, path: str):  # type: ignore[override]
        self.all_directories = self.get_directories()
        return super().lookup_path(path)


app.include_router(auth.router)
app.include_router(users.router)
app.include_router(catalog.router)
app.include_router(products.router)
app.include_router(photos.router)
app.include_router(shifts.router)
app.include_router(sales.router)
app.include_router(approvals.router)
app.include_router(reports.router)
app.include_router(reports.rules_router)
app.include_router(notifications.router)
app.include_router(notifications.admin_router)
# Фото товаров: /uploads/{sku}/{filename} (read-only, без листинга каталогов).
app.mount("/uploads", UploadsStaticFiles(), name="uploads")


@app.get("/health", tags=["system"], summary="Health-check API и DynamoDB/LocalStack")
def health() -> CustomJSONResponse:
    payload: dict[str, object] = {
        "status": "ok",
        "version": settings.app_version,
    }
    try:
        get_dynamodb_client().list_tables(Limit=1)
        payload["dynamodb"] = "ok"
    except Exception as exc:  # pragma: no cover - depends on environment
        payload["status"] = "degraded"
        payload["dynamodb"] = "error"
        payload["detail"] = str(exc)
        return CustomJSONResponse(content=payload, status_code=503)
    return CustomJSONResponse(content=payload)


@app.get("/api/v1/health", include_in_schema=False, tags=["system"])
def health_alias() -> CustomJSONResponse:
    return health()


@app.get(
    "/api/v1/integrations/samosale/status",
    tags=["integrations"],
    summary="Samosale: заглушка интеграции лояльности (MVP)",
)
def samosale_status() -> CustomJSONResponse:
    """Интеграция с Samosale намеренно не реализована на этапе 03 (placeholder)."""

    return CustomJSONResponse(
        content={
            "integration": "samosale",
            "enabled": bool(get_settings().samosale_enabled),
            "status": "stub",
            "message": "Samosale loyalty integration is a placeholder in MVP",
        }
    )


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
