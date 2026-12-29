import io
from datetime import datetime, timezone

from PIL import Image
from PIL.TiffImagePlugin import IFDRational


def yymm(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(timezone.utc)
    return dt.strftime("%y%m")


def auth_headers(seller_id: str = "u_elena") -> dict[str, str]:
    return {"X-Seller-ID": seller_id}


def problem_keys(body: dict) -> bool:
    return all(key in body for key in ("type", "title", "status", "detail"))


def make_product(sku: str, **overrides) -> dict:
    data = {
        "sku": sku,
        "name": "Платье тестовое",
        "brand": "TestBrand",
        "size": "S",
        "condition": "NEW",
        "price_in": 1000,
        "price_out": 2500,
        "max_discount_pct": 10,
        "location": "STORE_1",
        "images": [],
        "old_price": 5000,
        "product_type": "dress",
        "hue": 120,
        "pattern": "dots",
        "categories": ["Женское"],
        "description": "Тестовое описание",
    }
    data.update(overrides)
    return data


def image_bytes(
    fmt: str = "JPEG",
    color: tuple[int, int, int] = (196, 60, 110),
    size: tuple[int, int] = (80, 60),
) -> bytes:
    """Минимальное валидное изображение JPEG/PNG/WEBP через Pillow."""

    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def jpeg_with_exif(size: tuple[int, int] = (80, 40)) -> bytes:
    """JPEG с EXIF-ориентацией 6 (поворот на 90°), Make/Model и GPS-тегами."""

    image = Image.new("RGB", size, (20, 120, 200))
    exif = image.getexif()
    exif[0x010F] = "ColibriCam"
    exif[0x0110] = "Model X"
    exif[0x0112] = 6  # Orientation: rotate 90 CW
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (IFDRational(55, 1), IFDRational(44, 1), IFDRational(0, 1))
    gps[3] = "E"
    gps[4] = (IFDRational(37, 1), IFDRational(36, 1), IFDRational(0, 1))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()
