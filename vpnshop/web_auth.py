from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qsl


def _check_fresh_auth(auth_date: Any, max_age: int, now: int | None = None) -> bool:
    try:
        value = int(auth_date)
    except (TypeError, ValueError):
        return False
    current = int(time.time()) if now is None else now
    return value <= current + 60 and current - value <= max_age


def validate_miniapp_init_data(raw: str, bot_token: str, *, now: int | None = None) -> dict[str, Any] | None:
    """Validate Telegram's signed Mini App initData and return its user payload."""
    if not raw or len(raw) > 16_384:
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=64)
        data: dict[str, str] = {}
        for key, value in pairs:
            if key in data:
                return None
            data[key] = value
        provided_hash = data.pop("hash", "")
        if not hmac.compare_digest(provided_hash, provided_hash.lower()) or len(provided_hash) != 64:
            return None
        signed = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected = hmac.new(secret_key, signed.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, provided_hash):
            return None
        if not _check_fresh_auth(data.get("auth_date"), 5 * 60, now):
            return None
        user = json.loads(data.get("user", "null"))
        if not isinstance(user, dict) or isinstance(user.get("id"), bool) or not isinstance(user.get("id"), int) or user["id"] <= 0:
            return None
        return user
    except (ValueError, json.JSONDecodeError, UnicodeError):
        return None


def validate_telegram_login(payload: Any, bot_token: str, *, now: int | None = None) -> dict[str, Any] | None:
    """Validate the Telegram Login Widget callback before using its identity."""
    if not isinstance(payload, dict) or len(payload) > 16:
        return None
    data: dict[str, str] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not isinstance(value, (str, int)) or isinstance(value, bool):
            return None
        data[key] = str(value)
    provided_hash = data.pop("hash", "")
    if len(provided_hash) != 64:
        return None
    try:
        user_id = int(data.get("id", ""))
    except ValueError:
        return None
    if user_id <= 0 or not _check_fresh_auth(data.get("auth_date"), 15 * 60, now):
        return None
    signed = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected = hmac.new(secret_key, signed.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, provided_hash):
        return None
    return {"id": user_id, "username": data.get("username") or None}
