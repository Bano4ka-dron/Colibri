"""Безопасность: bcrypt-хэширование PIN, подписанные токены сессий, утилиты."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

import bcrypt

from .config import get_settings


def generate_pin() -> str:
    """Генерирует 4-значный PIN (0000–9999, ведущие нули сохраняются)."""

    return f"{secrets.randbelow(10000):04d}"


def hash_pin(pin: str, rounds: int | None = None) -> str:
    """bcrypt-хэш PIN. Сырой PIN не логируется и не хранится."""

    cost = rounds or get_settings().pin_bcrypt_rounds
    salt = bcrypt.gensalt(rounds=cost)
    return bcrypt.hashpw(str(pin).encode("utf-8"), salt).decode("ascii")


def verify_pin(pin: str, pin_hash: str) -> bool:
    """Проверяет PIN по bcrypt-хэшу (без исключений при битом хэше)."""

    try:
        return bcrypt.checkpw(str(pin).encode("utf-8"), str(pin_hash).encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def create_access_token(user_id: str) -> str:
    """HMAC-SHA256 подписанный токен (payload + подпись), без внешних библиотек."""

    settings = get_settings()
    exp = int(time.time()) + settings.auth_token_ttl_seconds
    payload = _b64url_encode(
        json.dumps({"sub": user_id, "exp": exp}, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        settings.auth_secret.encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload}.{_b64url_encode(signature)}"


def decode_access_token(token: str) -> str | None:
    """Возвращает user_id из валидного непросроченного токена, иначе None."""

    settings = get_settings()
    try:
        payload_part, signature_part = token.split(".", 1)
        expected = hmac.new(
            settings.auth_secret.encode("utf-8"),
            payload_part.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided = _b64url_decode(signature_part)
        if not hmac.compare_digest(expected, provided):
            return None
        payload: dict[str, Any] = json.loads(_b64url_decode(payload_part))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        sub = payload.get("sub")
        return str(sub) if sub else None
    except Exception:
        return None
