"""Pydantic-схемы и валидаторы API."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ─────────────────────────── Перечисления ───────────────────────────

class Condition(str, Enum):
    NEW = "NEW"
    USED = "USED"
    DEFECT = "DEFECT"


class Location(str, Enum):
    STORE_1 = "STORE_1"
    STORE_2 = "STORE_2"
    WAREHOUSE = "WAREHOUSE"


class ProductStatus(str, Enum):
    DRAFT = "DRAFT"
    AVAILABLE = "AVAILABLE"
    RESERVED = "RESERVED"
    IN_TRANSIT = "IN_TRANSIT"
    SOLD = "SOLD"
    WRITTEN_OFF = "WRITTEN_OFF"
    RETURNED = "RETURNED"
    REQUIRES_REPRICING = "REQUIRES_REPRICING"


class StoreId(str, Enum):
    STORE_1 = "STORE_1"
    STORE_2 = "STORE_2"


class DistributionMode(str, Enum):
    SOLO = "SOLO"
    SPLIT_50_50 = "SPLIT_50_50"


class ShiftStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


# ─────────────────────────── Валидация SKU ───────────────────────────

# Формат: YYMM-BRAND-XXXX, например 2612-PNK-0001.
# BRAND: 2–10 заглавных латинских букв/цифр, начинается с буквы.
SKU_REGEX = r"^\d{4}-[A-Z][A-Z0-9]{1,9}-\d{4}$"


def validate_sku(value: str) -> str:
    """Проверяет формат SKU и то, что месяц YYMM не позже текущего."""

    if not isinstance(value, str) or not re.fullmatch(SKU_REGEX, value):
        raise ValueError(
            "SKU must match format YYMM-BRAND-XXXX (e.g. 2612-PNK-0001): "
            "4 digits of year/month, uppercase brand code, 4 digits"
        )

    yymm = int(value[:4])
    month = yymm % 100
    if month < 1 or month > 12:
        raise ValueError("SKU month part YYMM must contain a valid month 01..12")

    now = datetime.now(timezone.utc)
    current_yymm = (now.year % 100) * 100 + now.month
    if yymm > current_yymm:
        raise ValueError(
            f"SKU month YYMM ({value[:4]}) must not be later than the current month "
            f"({current_yymm:04d})"
        )
    return value


Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
DiscountPct = Annotated[int, Field(ge=0, le=100)]


# ─────────────────────────── Товары ───────────────────────────

class PublicProductBase(BaseModel):
    """Поля товара, безопасные для публичной витрины (без price_in)."""

    model_config = ConfigDict(use_enum_values=False)

    sku: str
    name: str = Field(min_length=1, max_length=200)
    brand: str = Field(min_length=1, max_length=80)
    size: str = Field(min_length=1, max_length=32)
    condition: Condition
    price_out: Money
    max_discount_pct: DiscountPct
    location: Location
    status: ProductStatus = ProductStatus.AVAILABLE
    is_ai_draft: bool = False
    images: list[str] = Field(default_factory=list)

    # Необязательные поля для отображения витрины (сохранены из старой вёрстки).
    old_price: Money | None = None
    product_type: str | None = Field(default=None, max_length=32)
    hue: int | None = Field(default=None, ge=0, le=359)
    pattern: str | None = Field(default=None, max_length=16)
    categories: list[str] = Field(default_factory=list)
    description: str | None = Field(default=None, max_length=4000)
    # Признаки возврата (ТЗ этап 03)
    was_returned: bool = False
    return_comment: str | None = Field(default=None, max_length=2000)
    return_label: str | None = Field(default=None, max_length=64)
    requires_review: bool = False

    @field_validator("name", "brand", "size", mode="before")
    @classmethod
    def _strip_required(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value

    @field_validator("sku")
    @classmethod
    def _validate_sku(cls, value: str) -> str:
        return validate_sku(value)


class ProductCreate(PublicProductBase):
    price_in: Money

    @model_validator(mode="after")
    def _ai_draft_is_always_draft(self) -> "ProductCreate":
        if self.is_ai_draft:
            self.status = ProductStatus.DRAFT
        return self


class ProductReplace(PublicProductBase):
    """Полная замена карточки (PUT). SKU берётся из пути."""

    sku: str | None = None  # type: ignore[assignment]
    price_in: Money

    @field_validator("sku")
    @classmethod
    def _validate_optional_sku(cls, value: str | None) -> str | None:
        if value is not None:
            return validate_sku(value)
        return value

    @model_validator(mode="after")
    def _ai_draft_is_always_draft(self) -> "ProductReplace":
        if self.is_ai_draft:
            self.status = ProductStatus.DRAFT
        return self


class ProductOut(PublicProductBase):
    price_in: Money
    created_at: str
    updated_at: str
    # Заполняются только эндпоинтом списания (POST /api/v1/products/{sku}/write-off).
    write_off_reason: str | None = None
    write_off_at: str | None = None


class PublicProductOut(PublicProductBase):
    """Публичный ответ: price_in физически отсутствует в модели."""

    created_at: str
    updated_at: str


class CatalogResponse(BaseModel):
    items: list[PublicProductOut]
    total: int


class AdminProductsResponse(BaseModel):
    items: list[ProductOut]
    total: int


class ProductDeletedResponse(BaseModel):
    sku: str
    deleted: bool = True


# ─────────────────────────── Фотографии товара ───────────────────────────

class PhotoOut(BaseModel):
    filename: str
    url: str
    size: int = Field(ge=0)
    is_main: bool


class PhotoListResponse(BaseModel):
    sku: str
    items: list[PhotoOut]
    total: int


class PhotoOrderRequest(BaseModel):
    filenames: list[str] = Field(min_length=1, max_length=100)


class WriteOffRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def _strip_reason(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value


# ─────────────────────────── Смены ───────────────────────────

class ShiftOpenRequest(BaseModel):
    # Stage 03: branch_id/opener_id/partner_id/mode; Stage 1: store_id/primary_seller_id/partner_seller_id
    store_id: StoreId | None = None
    branch_id: str | None = Field(default=None, max_length=100)
    primary_seller_id: str | None = Field(default=None, max_length=100)
    opener_id: str | None = Field(default=None, max_length=100)
    partner_seller_id: str | None = Field(default=None, max_length=100)
    partner_id: str | None = Field(default=None, max_length=100)
    mode: str | None = Field(default=None, max_length=32)

    @field_validator(
        "primary_seller_id", "partner_seller_id", "opener_id", "partner_id", "branch_id", mode="before"
    )
    @classmethod
    def _strip_seller(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value

    @field_validator("partner_seller_id", "partner_id", "opener_id", "primary_seller_id", "branch_id", mode="before")
    @classmethod
    def _empty_is_none(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and not value:
            return None
        return value

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> "ShiftOpenRequest":
        if self.primary_seller_id is None:
            self.primary_seller_id = self.opener_id
        if self.opener_id is None:
            self.opener_id = self.primary_seller_id
        if self.partner_seller_id is None:
            self.partner_seller_id = self.partner_id
        if self.partner_id is None:
            self.partner_id = self.partner_seller_id
        if (
            self.primary_seller_id
            and self.partner_seller_id is not None
            and self.partner_seller_id == self.primary_seller_id
        ):
            raise ValueError("partner_seller_id must differ from primary_seller_id")
        if self.mode and self.mode.upper() in ("SOLO", "SINGLE", "ОДИНОЧНАЯ"):
            self.partner_seller_id = None
            self.partner_id = None
        if self.store_id is not None:
            if self.branch_id is None:
                self.branch_id = self.store_id.value
        elif self.branch_id == "WAREHOUSE":
            raise ValueError("Warehouse cannot open a shift")
        return self


class ShiftCloseRequest(BaseModel):
    snapshot_sales_total: Money = Decimal("0")


class ShiftOut(BaseModel):
    shift_id: str
    store_id: str
    primary_seller_id: str
    partner_seller_id: str | None = None
    distribution_mode: DistributionMode
    opened_at: str
    closed_at: str | None = None
    status: ShiftStatus
    snapshot_sales_total: Decimal = Decimal("0")
    # Поля ТЗ этапа 03 (совмещены с обратной совместимостью Stage 1)
    opener_id: str | None = None
    partner_id: str | None = None
    auto_closed: bool = False
    last_activity: str | None = None
    opened_at_ts: int | None = None
    closed_at_ts: int | None = None
    last_activity_ts: int | None = None
    split_ratio: str | None = None


class ShiftHistoryResponse(BaseModel):
    items: list[ShiftOut]
    total: int
    limit: int
    next_cursor: str | None = None

# ─────────────────────────── Сотрудники / Auth ───────────────────────────

class UserRole(str, Enum):
    SELLER = "SELLER"
    MANAGER = "MANAGER"
    ADMIN = "ADMIN"


class UserStatus(str, Enum):
    ACTIVE = "ACTIVE"
    FIRED = "FIRED"


class LoginRequest(BaseModel):
    pin: str = Field(min_length=1, max_length=32)

    @field_validator("pin", mode="before")
    @classmethod
    def _strip_pin(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: dict


class UserCreateRequest(BaseModel):
    full_name: str = Field(min_length=1, max_length=200)
    role: UserRole
    branch_id: str = Field(min_length=1, max_length=100)

    @field_validator("full_name", "branch_id", mode="before")
    @classmethod
    def _strip_fields(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value


class PaymentEntry(BaseModel):
    type: str = Field(min_length=1, max_length=32)
    amount: Decimal = Field(max_digits=12, decimal_places=2)


class SaleCreateRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=100)
    shift_id: str | None = Field(default=None, max_length=100)
    branch_id: str | None = Field(default=None, max_length=100)
    store_id: str | None = Field(default=None, max_length=100)
    quantity: int = Field(default=1, ge=1, le=1000)
    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    discount_pct: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    discount: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    payment_type: str | None = Field(default=None, max_length=32)
    payment_method: str | None = Field(default=None, max_length=32)
    payments: list[Any] | None = None
    comment: str | None = Field(default=None, max_length=2000)
    client_id: str | None = Field(default=None, max_length=100)
    actual_received_amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    actual_received: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    seller_id: str | None = Field(default=None, max_length=100)
    defect: bool = False
    reason: str | None = Field(default=None, max_length=2000)


class DiscountDecisionRequest(BaseModel):
    approved_discount: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    discount_pct: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    discount: Decimal | None = Field(default=None, ge=0, le=100, max_digits=5, decimal_places=2)
    comment: str | None = Field(default=None, max_length=2000)
    reason: str | None = Field(default=None, max_length=2000)


class ReturnCreateRequest(BaseModel):
    sale_id: str | None = Field(default=None, max_length=100)
    receipt_number: str | None = Field(default=None, max_length=100)
    sku: str | None = Field(default=None, max_length=100)
    reason: str | None = Field(default=None, max_length=2000)
    return_comment: str | None = Field(default=None, max_length=2000)
    comment: str | None = Field(default=None, max_length=2000)
    defect: bool = False
    refund_method: str | None = Field(default=None, max_length=32)
    amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    shift_id: str | None = Field(default=None, max_length=100)


class CategoryRuleRequest(BaseModel):
    max_discount_pct: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)
    min_margin_pct: Decimal = Field(default=Decimal("0"), ge=0, le=100, max_digits=5, decimal_places=2)

class RepriceRequest(BaseModel):
    new_price_out: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    new_price_in: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    comment: str | None = Field(default=None, max_length=2000)
