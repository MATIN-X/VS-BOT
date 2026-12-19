from __future__ import annotations

import os
import json
import re
from ssl import SSLContext, PROTOCOL_TLS_SERVER, TLSVersion
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


def _positive_int(name: str, default: int, *, maximum: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 1 or value > maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    admin_ids: frozenset[int]
    role_ids: dict[str, frozenset[int]]
    encryption_key: str
    payment_instructions: str
    payment_cardholder: str
    support_username: str
    phone_verification_required: bool
    required_channel_id: str | None
    required_channel_url: str | None
    bale_bot_token: str | None
    bale_provider_token: str | None
    bale_bot_username: str | None
    telegram_bot_username: str | None
    mini_app_url: str | None
    db_path: Path
    web_bind_host: str
    web_bind_port: int
    web_tls_cert_file: Path | None
    web_tls_key_file: Path | None
    order_ttl_minutes: int
    rate_limit_count: int
    rate_limit_window_seconds: int
    bot_mode: str
    webhook_bind_host: str
    webhook_bind_port: int
    webhook_public_url: str
    webhook_path: str
    webhook_secret: str
    webhook_tls_cert_file: Path | None
    webhook_tls_key_file: Path | None
    panel_configs: dict[str, dict]

    def ids_for_role(self, role: str) -> frozenset[int]:
        """Return a role's users plus owners, who always retain full access."""
        return self.admin_ids | self.role_ids.get(role, frozenset())

    @property
    def staff_ids(self) -> frozenset[int]:
        staff = set(self.admin_ids)
        for ids in self.role_ids.values():
            staff.update(ids)
        return frozenset(staff)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(override=False)

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token or ":" not in bot_token:
            raise ValueError("BOT_TOKEN is missing or malformed")

        raw_admins = os.getenv("ADMIN_IDS", "").strip()
        try:
            admin_ids = frozenset(int(part.strip()) for part in raw_admins.split(",") if part.strip())
        except ValueError as exc:
            raise ValueError("ADMIN_IDS must contain comma-separated numeric Telegram IDs") from exc
        if not admin_ids or any(admin_id <= 0 for admin_id in admin_ids):
            raise ValueError("Set at least one positive numeric Telegram user ID in ADMIN_IDS")

        raw_roles = os.getenv("ROLE_IDS_JSON", "{}").strip() or "{}"
        try:
            parsed_roles = json.loads(raw_roles)
        except json.JSONDecodeError as exc:
            raise ValueError("ROLE_IDS_JSON must be valid JSON") from exc
        allowed_roles = {"finance", "support", "technical"}
        if not isinstance(parsed_roles, dict) or any(role not in allowed_roles for role in parsed_roles):
            raise ValueError("ROLE_IDS_JSON must be an object with only finance, support, and technical keys")
        role_ids: dict[str, frozenset[int]] = {role: frozenset() for role in allowed_roles}
        for role, raw_ids in parsed_roles.items():
            if not isinstance(raw_ids, list):
                raise ValueError(f"ROLE_IDS_JSON.{role} must be a JSON array of positive numeric user IDs")
            ids: set[int] = set()
            for raw_id in raw_ids:
                if isinstance(raw_id, bool) or not str(raw_id).isdigit():
                    raise ValueError(f"ROLE_IDS_JSON.{role} must contain only positive numeric user IDs")
                user_id = int(raw_id)
                if user_id <= 0:
                    raise ValueError(f"ROLE_IDS_JSON.{role} must contain only positive numeric user IDs")
                ids.add(user_id)
            role_ids[role] = frozenset(ids)

        encryption_key = os.getenv("ENCRYPTION_KEY", "").strip()
        if not encryption_key:
            raise ValueError("ENCRYPTION_KEY is required; generate a Fernet key before starting")

        db_path = Path(os.getenv("DB_PATH", "data/vpnbot.sqlite3")).expanduser()
        if not db_path.is_absolute():
            db_path = Path.cwd() / db_path

        bot_mode = os.getenv("BOT_MODE", "polling").strip().lower()
        if bot_mode not in {"polling", "webhook"}:
            raise ValueError("BOT_MODE must be polling or webhook")

        webhook_host = os.getenv("WEBHOOK_BIND_HOST", "127.0.0.1").strip()
        webhook_port = _positive_int("WEBHOOK_BIND_PORT", 8080, maximum=65535)
        webhook_public_url = os.getenv("WEBHOOK_PUBLIC_URL", "").strip().rstrip("/")
        webhook_path = os.getenv("WEBHOOK_PATH", "/telegram/webhook").strip()
        if not webhook_path.startswith("/") or len(webhook_path) > 200:
            raise ValueError("WEBHOOK_PATH must start with / and be at most 200 characters")
        if any(char in webhook_path for char in "?#\\\\"):
            raise ValueError("WEBHOOK_PATH cannot contain query, fragment, or backslash characters")

        webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
        cert_raw = os.getenv("WEBHOOK_TLS_CERT_FILE", "").strip()
        key_raw = os.getenv("WEBHOOK_TLS_KEY_FILE", "").strip()
        webhook_tls_cert_file = Path(cert_raw).expanduser() if cert_raw else None
        webhook_tls_key_file = Path(key_raw).expanduser() if key_raw else None
        if bool(webhook_tls_cert_file) != bool(webhook_tls_key_file):
            raise ValueError("Set both WEBHOOK_TLS_CERT_FILE and WEBHOOK_TLS_KEY_FILE, or leave both empty behind a TLS reverse proxy")
        if webhook_tls_cert_file and webhook_tls_key_file:
            if not webhook_tls_cert_file.is_file() or not webhook_tls_key_file.is_file():
                raise ValueError("Webhook TLS certificate and key files must exist and be readable")
        if bot_mode == "webhook":
            parsed = urlsplit(webhook_public_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("WEBHOOK_PUBLIC_URL must be a public HTTPS URL without embedded credentials")
            if parsed.path or parsed.query or parsed.fragment:
                raise ValueError("WEBHOOK_PUBLIC_URL must contain only scheme, host, and optional supported port; use WEBHOOK_PATH for the route")
            if parsed.port and parsed.port not in {443, 80, 88, 8443}:
                raise ValueError("Telegram webhooks only support public ports 443, 80, 88, and 8443")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", webhook_secret):
                raise ValueError("WEBHOOK_SECRET must be 1-256 characters using letters, digits, _ or -")

        raw_panels = os.getenv("PANEL_CONFIGS_JSON", "{}").strip() or "{}"
        try:
            panel_configs = json.loads(raw_panels)
        except json.JSONDecodeError as exc:
            raise ValueError("PANEL_CONFIGS_JSON must be valid JSON") from exc
        if not isinstance(panel_configs, dict):
            raise ValueError("PANEL_CONFIGS_JSON must be a JSON object")
        for panel_key, panel in panel_configs.items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", str(panel_key)) or not isinstance(panel, dict):
                raise ValueError("Panel keys must be 1-40 letters, digits, underscores, or hyphens; each value must be an object")
            if panel.get("type") not in {"marzban", "marzneshin", "pasarguard", "3x-ui", "hiddify", "rebecca", "custom"}:
                raise ValueError(f"Unsupported panel type for panel key {panel_key}")
            base_url = str(panel.get("base_url", "")).strip()
            parsed_panel = urlsplit(base_url)
            if parsed_panel.scheme != "https" or not parsed_panel.hostname or parsed_panel.username or parsed_panel.password:
                raise ValueError(f"Panel {panel_key} base_url must be HTTPS without embedded credentials")
            if parsed_panel.query or parsed_panel.fragment:
                raise ValueError(f"Panel {panel_key} base_url cannot include a query string or fragment")
            if not isinstance(panel.get("options", {}), dict):
                raise ValueError(f"Panel {panel_key} options must be a JSON object")

        phone_required_raw = os.getenv("REQUIRE_PHONE_VERIFICATION", "true").strip().lower()
        if phone_required_raw not in {"true", "false", "1", "0", "yes", "no"}:
            raise ValueError("REQUIRE_PHONE_VERIFICATION must be true or false")
        phone_verification_required = phone_required_raw in {"true", "1", "yes"}

        required_channel_id = os.getenv("REQUIRED_CHANNEL_ID", "").strip() or None
        required_channel_url = os.getenv("REQUIRED_CHANNEL_URL", "").strip() or None
        if bool(required_channel_id) != bool(required_channel_url):
            raise ValueError("Set both REQUIRED_CHANNEL_ID and REQUIRED_CHANNEL_URL, or leave both empty")
        if required_channel_id and not re.fullmatch(r"(?:@[A-Za-z0-9_]{5,32}|-100\d{5,20})", required_channel_id):
            raise ValueError("REQUIRED_CHANNEL_ID must be a channel @username or a -100... channel ID")
        if required_channel_url:
            channel_url = urlsplit(required_channel_url)
            if channel_url.scheme != "https" or channel_url.hostname not in {"t.me", "www.t.me"} or not channel_url.path.strip("/"):
                raise ValueError("REQUIRED_CHANNEL_URL must be an HTTPS t.me channel or invite link")

        bale_bot_token = os.getenv("BALE_BOT_TOKEN", "").strip() or None
        bale_provider_token = os.getenv("BALE_PROVIDER_TOKEN", "").strip() or None
        bale_bot_username = os.getenv("BALE_BOT_USERNAME", "").strip().lstrip("@") or None
        if bool(bale_bot_token) != bool(bale_provider_token):
            raise ValueError("Set both BALE_BOT_TOKEN and BALE_PROVIDER_TOKEN, or leave both empty")
        if bale_bot_token and not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,256}", bale_bot_token):
            raise ValueError("BALE_BOT_TOKEN has an invalid format")
        if bale_provider_token and (len(bale_provider_token) > 256 or any(char.isspace() for char in bale_provider_token)):
            raise ValueError("BALE_PROVIDER_TOKEN has an invalid format")
        if bale_bot_username and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", bale_bot_username):
            raise ValueError("BALE_BOT_USERNAME must be a 5-32 character username")

        telegram_bot_username = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@") or None
        if telegram_bot_username and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", telegram_bot_username):
            raise ValueError("TELEGRAM_BOT_USERNAME must be a 5-32 character username")
        mini_app_url = os.getenv("MINI_APP_URL", "").strip() or None
        if mini_app_url:
            mini_url = urlsplit(mini_app_url)
            if mini_url.scheme != "https" or not mini_url.hostname or mini_url.username or mini_url.password or mini_url.query or mini_url.fragment:
                raise ValueError("MINI_APP_URL must be an HTTPS URL without embedded credentials, query, or fragment")

        web_bind_host = os.getenv("WEB_BIND_HOST", "127.0.0.1").strip()
        web_bind_port = _positive_int("WEB_BIND_PORT", 8081, maximum=65535)
        web_cert_raw = os.getenv("WEB_TLS_CERT_FILE", "").strip()
        web_key_raw = os.getenv("WEB_TLS_KEY_FILE", "").strip()
        web_tls_cert_file = Path(web_cert_raw).expanduser() if web_cert_raw else None
        web_tls_key_file = Path(web_key_raw).expanduser() if web_key_raw else None
        if bool(web_tls_cert_file) != bool(web_tls_key_file):
            raise ValueError("Set both WEB_TLS_CERT_FILE and WEB_TLS_KEY_FILE, or leave both empty behind a TLS reverse proxy")
        if web_tls_cert_file and web_tls_key_file:
            if not web_tls_cert_file.is_file() or not web_tls_key_file.is_file():
                raise ValueError("Web TLS certificate and key files must exist and be readable")

        return cls(
            bot_token=bot_token,
            admin_ids=admin_ids,
            role_ids=role_ids,
            encryption_key=encryption_key,
            payment_instructions=os.getenv("PAYMENT_INSTRUCTIONS", "").strip(),
            payment_cardholder=os.getenv("PAYMENT_CARDHOLDER", "").strip(),
            support_username=os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@"),
            phone_verification_required=phone_verification_required,
            required_channel_id=required_channel_id,
            required_channel_url=required_channel_url,
            bale_bot_token=bale_bot_token,
            bale_provider_token=bale_provider_token,
            bale_bot_username=bale_bot_username,
            telegram_bot_username=telegram_bot_username,
            mini_app_url=mini_app_url,
            db_path=db_path,
            web_bind_host=web_bind_host,
            web_bind_port=web_bind_port,
            web_tls_cert_file=web_tls_cert_file,
            web_tls_key_file=web_tls_key_file,
            order_ttl_minutes=_positive_int("ORDER_TTL_MINUTES", 20, maximum=240),
            rate_limit_count=_positive_int("RATE_LIMIT_COUNT", 12, maximum=1000),
            rate_limit_window_seconds=_positive_int("RATE_LIMIT_WINDOW_SECONDS", 10, maximum=3600),
            bot_mode=bot_mode,
            webhook_bind_host=webhook_host,
            webhook_bind_port=webhook_port,
            webhook_public_url=webhook_public_url,
            webhook_path=webhook_path,
            webhook_secret=webhook_secret,
            webhook_tls_cert_file=webhook_tls_cert_file,
            webhook_tls_key_file=webhook_tls_key_file,
            panel_configs=panel_configs,
        )

    def webhook_ssl_context(self) -> SSLContext | None:
        if not self.webhook_tls_cert_file or not self.webhook_tls_key_file:
            return None
        context = SSLContext(PROTOCOL_TLS_SERVER)
        context.minimum_version = TLSVersion.TLSv1_2
        context.load_cert_chain(
            certfile=str(self.webhook_tls_cert_file),
            keyfile=str(self.webhook_tls_key_file),
        )
        return context

    def web_ssl_context(self) -> SSLContext | None:
        if not self.web_tls_cert_file or not self.web_tls_key_file:
            return None
        context = SSLContext(PROTOCOL_TLS_SERVER)
        context.minimum_version = TLSVersion.TLSv1_2
        context.load_cert_chain(certfile=str(self.web_tls_cert_file), keyfile=str(self.web_tls_key_file))
        return context

