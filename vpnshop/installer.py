from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
_TOKEN_TTL_SECONDS = 15 * 60
_MAX_BODY_BYTES = 64 * 1024
_PANEL_TYPES = {"marzban", "marzneshin", "pasarguard", "3x-ui", "hiddify", "rebecca", "custom"}


class SetupError(ValueError):
    pass


def _read_config(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise SetupError("فرم نصب معتبر نیست.")
    bot_token = _text(payload, "bot_token", 256)
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,256}", bot_token):
        raise SetupError("توکن ربات تلگرام معتبر نیست.")
    admins = _text(payload, "admin_ids", 1000)
    raw_ids = [part.strip() for part in admins.split(",") if part.strip()]
    if not raw_ids or any(not re.fullmatch(r"[0-9]{1,20}", part) or int(part) <= 0 for part in raw_ids):
        raise SetupError("حداقل یک شناسهٔ عددی و مثبت برای مالک وارد کنید.")
    admin_ids = ",".join(dict.fromkeys(raw_ids))

    instructions = _text(payload, "payment_instructions", 2000)
    bale_token = _text(payload, "bale_bot_token", 256)
    provider_token = _text(payload, "bale_provider_token", 256)
    if bool(bale_token) != bool(provider_token):
        raise SetupError("برای فعال‌کردن بله، هر دو توکن بله را وارد کنید.")
    if bale_token and not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,256}", bale_token):
        raise SetupError("توکن ربات بله قالب معتبری ندارد.")
    if provider_token and (len(provider_token) > 256 or any(char.isspace() for char in provider_token)):
        raise SetupError("Provider token بله قالب معتبری ندارد.")
    if not instructions and not bale_token:
        raise SetupError("حداقل یک روش پرداخت، کارت‌به‌کارت یا بله، تنظیم کنید.")

    telegram_username = _username(payload, "telegram_bot_username")
    bale_username = _username(payload, "bale_bot_username")
    support_username = _username(payload, "support_username")
    required_channel_id = _text(payload, "required_channel_id", 80)
    required_channel_url = _text(payload, "required_channel_url", 500)
    if bool(required_channel_id) != bool(required_channel_url):
        raise SetupError("برای قفل کانال، شناسه و پیوند را هر دو وارد کنید.")
    if required_channel_id and not re.fullmatch(r"(?:@[A-Za-z0-9_]{5,32}|-100\d{5,20})", required_channel_id):
        raise SetupError("شناسهٔ کانال معتبر نیست.")
    if required_channel_url:
        try:
            url = urlsplit(required_channel_url)
            channel_port = url.port
        except ValueError:
            raise SetupError("پیوند کانال معتبر نیست.") from None
        if url.scheme != "https" or url.hostname not in {"t.me", "www.t.me"} or not url.path.strip("/") or channel_port not in {None, 443} or url.username or url.password or url.query or url.fragment:
            raise SetupError("پیوند کانال باید HTTPS و از دامنهٔ t.me باشد.")
    mini_app_url = _https_url(_text(payload, "mini_app_url", 1000), "آدرس Mini App")

    panel_text = _text(payload, "panel_configs_json", 32_000) or "{}"
    try:
        panels = json.loads(panel_text)
    except json.JSONDecodeError:
        raise SetupError("تنظیمات پنل‌ها JSON معتبر نیست.") from None
    if not isinstance(panels, dict):
        raise SetupError("ریشهٔ تنظیمات پنل‌ها باید شیء JSON باشد.")
    for key, panel in panels.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(key)) or not isinstance(panel, dict):
            raise SetupError("کلید یا ساختار یکی از تنظیمات پنل معتبر نیست.")
        if panel.get("type") not in _PANEL_TYPES:
            raise SetupError(f"نوع پنل برای کلید {key} پشتیبانی نمی‌شود.")
        _https_url(str(panel.get("base_url", "")), f"آدرس پنل {key}")
        if not isinstance(panel.get("options", {}), dict):
            raise SetupError(f"options پنل {key} باید شیء JSON باشد.")

    bot_mode = _text(payload, "bot_mode", 16) or "polling"
    if bot_mode not in {"polling", "webhook"}:
        raise SetupError("حالت اجرا معتبر نیست.")
    values: dict[str, str] = {
        "BOT_TOKEN": bot_token,
        "ADMIN_IDS": admin_ids,
        "ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
        "PAYMENT_INSTRUCTIONS": instructions,
        "PAYMENT_CARDHOLDER": _text(payload, "payment_cardholder", 120),
        "SUPPORT_USERNAME": support_username,
        "REQUIRE_PHONE_VERIFICATION": "true" if payload.get("require_phone") is True else "false",
        "DB_PATH": "data/vpnbot.sqlite3",
        "BOT_MODE": bot_mode,
        "WEB_BIND_HOST": _text(payload, "web_bind_host", 200) or "127.0.0.1",
        "WEB_BIND_PORT": _port(_text(payload, "web_bind_port", 8) or "8081", "پورت وب"),
        "PANEL_CONFIGS_JSON": json.dumps(panels, ensure_ascii=False, separators=(",", ":")),
    }
    if telegram_username:
        values["TELEGRAM_BOT_USERNAME"] = telegram_username
    if bale_token:
        values["BALE_BOT_TOKEN"] = bale_token
        values["BALE_PROVIDER_TOKEN"] = provider_token
    if bale_username:
        values["BALE_BOT_USERNAME"] = bale_username
    if required_channel_id:
        values["REQUIRED_CHANNEL_ID"] = required_channel_id
        values["REQUIRED_CHANNEL_URL"] = required_channel_url
    if mini_app_url:
        values["MINI_APP_URL"] = mini_app_url

    if bot_mode == "webhook":
        public_url = _text(payload, "webhook_public_url", 1000)
        try:
            parsed = urlsplit(public_url)
            public_port = parsed.port
        except ValueError:
            raise SetupError("آدرس webhook معتبر نیست.") from None
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise SetupError("آدرس webhook باید HTTPS و فقط شامل دامنه و پورت باشد.")
        if public_port is not None and public_port not in {443, 80, 88, 8443}:
            raise SetupError("پورت عمومی webhook باید 443، 80، 88 یا 8443 باشد.")
        cert = _text(payload, "webhook_tls_cert_file", 1000)
        key = _text(payload, "webhook_tls_key_file", 1000)
        if bool(cert) != bool(key):
            raise SetupError("مسیر گواهی و کلید TLS را هر دو وارد کنید یا هر دو خالی بگذارید.")
        if cert and (not Path(cert).is_file() or not Path(key).is_file()):
            raise SetupError("فایل‌های گواهی و کلید TLS پیدا نشدند.")
        bind_host = _text(payload, "webhook_bind_host", 200) or "127.0.0.1"
        if not cert:
            try:
                local_listener = ipaddress.ip_address(bind_host).is_loopback
            except ValueError:
                local_listener = bind_host.lower() == "localhost"
            if not local_listener:
                raise SetupError("بدون TLS مستقیم، listener webhook را فقط روی 127.0.0.1 یا ::1 ببندید و TLS را به reverse proxy بسپارید.")
        values.update({
            "WEBHOOK_BIND_HOST": bind_host,
            "WEBHOOK_BIND_PORT": _port(_text(payload, "webhook_bind_port", 8) or "18081", "پورت webhook"),
            "WEBHOOK_PUBLIC_URL": public_url,
            "WEBHOOK_PATH": "/telegram/webhook",
            "WEBHOOK_SECRET": secrets.token_urlsafe(32),
        })
        if cert:
            values["WEBHOOK_TLS_CERT_FILE"] = cert
            values["WEBHOOK_TLS_KEY_FILE"] = key
    return values


def _text(payload: dict[str, Any], key: str, limit: int) -> str:
    value = payload.get(key, "")
    if not isinstance(value, str):
        raise SetupError(f"فیلد {key} معتبر نیست.")
    value = value.strip()
    if len(value) > limit:
        raise SetupError(f"فیلد {key} بیش از حد طولانی است.")
    return value


def _username(payload: dict[str, Any], key: str) -> str:
    value = _text(payload, key, 40).lstrip("@")
    if value and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", value):
        raise SetupError(f"نام کاربری {key} معتبر نیست.")
    return value


def _https_url(value: str, label: str) -> str:
    if not value:
        return ""
    try:
        url = urlsplit(value)
        url.port
    except ValueError:
        raise SetupError(f"{label} معتبر نیست.") from None
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise SetupError(f"{label} باید HTTPS و بدون اطلاعات ورود، query یا fragment باشد.")
    return value


def _port(value: str, label: str) -> str:
    try:
        port = int(value)
    except ValueError:
        raise SetupError(f"{label} باید عدد باشد.") from None
    if not 1 <= port <= 65535:
        raise SetupError(f"{label} باید بین ۱ تا ۶۵۵۳۵ باشد.")
    return str(port)


def _write_environment(project_dir: Path, values: dict[str, str]) -> None:
    if not (project_dir / "main.py").is_file() or not (project_dir / "requirements.txt").is_file():
        raise SetupError("نصب‌گر را از پوشهٔ اصلی پروژه اجرا کنید.")
    target = project_dir / ".env"
    if target.exists() or target.is_symlink():
        raise FileExistsError(".env already exists")
    data_dir = project_dir / "data"
    if data_dir.is_symlink() or (data_dir.exists() and not data_dir.is_dir()):
        raise SetupError("مسیر data باید یک پوشهٔ واقعی باشد، نه فایل یا پیوند نمادین.")
    data_dir.mkdir(mode=0o700, exist_ok=True)
    try:
        data_dir.chmod(0o700)
    except OSError:
        pass
    content = "# Generated by the one-time VPN shop installer. Keep this file private.\n"
    content += "".join(f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items())
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            file.write(content)
        try:
            target.chmod(0o600)
        except OSError:
            pass
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _same_origin(origin: str, host_header: str, public_base_url: str) -> bool:
    """Reject cross-site browser posts to the one-time setup endpoint."""
    try:
        origin_url = urlsplit(origin)
        base_url = urlsplit(public_base_url)
        request_host = urlsplit("//" + host_header)
        origin_port = origin_url.port or (443 if origin_url.scheme == "https" else 80)
        base_port = base_url.port or (443 if base_url.scheme == "https" else 80)
        request_port = request_host.port or base_port
    except ValueError:
        return False
    if not origin_url.scheme or not origin_url.hostname or not request_host.hostname:
        return False
    if origin_url.username or origin_url.password or origin_url.path or origin_url.query or origin_url.fragment:
        return False
    return (
        origin_url.scheme.lower() == base_url.scheme.lower()
        and origin_url.hostname.lower() == base_url.hostname.lower()
        and origin_port == base_port
        and request_host.hostname.lower() == base_url.hostname.lower()
        and request_port == base_port
    )


def run_installer() -> None:
    project_dir = ROOT.resolve()
    if not (project_dir / "main.py").is_file():
        raise SystemExit("فایل‌های اصلی پروژه پیدا نشدند؛ بستهٔ کامل پروژه را نگه دارید.")
    if sys.version_info < (3, 11):
        raise SystemExit("برای این پروژه Python 3.11 یا جدیدتر لازم است.")
    if (project_dir / ".env").exists() or (project_dir / ".env").is_symlink():
        raise SystemExit("فایل .env از قبل وجود دارد؛ نصب‌گر آن را بازنویسی نمی‌کند.")
    if not os.access(project_dir, os.W_OK):
        raise SystemExit("نصب‌گر اجازهٔ ساخت .env در پوشهٔ پروژه را ندارد.")
    bind_host = os.getenv("INSTALLER_BIND_HOST", "127.0.0.1").strip()
    try:
        port = int(os.getenv("INSTALLER_PORT", "8088"))
    except ValueError:
        raise SystemExit("INSTALLER_PORT باید عدد باشد.") from None
    if not 1 <= port <= 65535:
        raise SystemExit("INSTALLER_PORT باید بین ۱ تا ۶۵۵۳۵ باشد.")
    cert_path = os.getenv("INSTALLER_TLS_CERT_FILE", "").strip()
    key_path = os.getenv("INSTALLER_TLS_KEY_FILE", "").strip()
    if bool(cert_path) != bool(key_path):
        raise SystemExit("برای TLS نصب‌گر، مسیر گواهی و کلید را هر دو وارد کنید.")
    try:
        is_loopback = ipaddress.ip_address(bind_host).is_loopback
    except ValueError:
        is_loopback = bind_host.lower() == "localhost"
    if not is_loopback and not cert_path:
        raise SystemExit("نصب‌گر روی میزبان عمومی بدون TLS مستقیم اجرا نمی‌شود؛ از loopback پشت proxy HTTPS یا گواهی TLS استفاده کنید.")
    if cert_path and (not Path(cert_path).is_file() or not Path(key_path).is_file()):
        raise SystemExit("فایل‌های TLS نصب‌گر پیدا نشدند.")
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    expiry = time.monotonic() + _TOKEN_TTL_SECONDS
    completed = threading.Event()
    class SetupHandler(BaseHTTPRequestHandler):
        server_version = "VPNShopInstaller"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:
            return

        def setup(self) -> None:
            self.request.settimeout(10)
            super().setup()

        def _send(self, status: int, content: bytes, content_type: str, *, no_store: bool = True) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store" if no_store else "public, max-age=300")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _valid_token(self) -> bool:
            if time.monotonic() > expiry or completed.is_set():
                return False
            candidate = self.headers.get("X-Setup-Token", "")
            if not 40 <= len(candidate) <= 128:
                return False
            candidate_hash = hashlib.sha256(candidate.encode("utf-8", errors="ignore")).hexdigest()
            return hmac.compare_digest(candidate_hash, token_hash)

        def do_GET(self) -> None:
            if self.path in {"/installer.css", "/installer.js"}:
                name = "installer.css" if self.path.endswith(".css") else "installer.js"
                try:
                    body = (WEB_DIR / name).read_bytes()
                except OSError:
                    self._send(404, b"Not found", "text/plain; charset=utf-8")
                    return
                kind = "text/css; charset=utf-8" if name.endswith(".css") else "application/javascript; charset=utf-8"
                self._send(200, body, kind, no_store=False)
                return
            if self.path != "/":
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            try:
                body = (WEB_DIR / "installer.html").read_bytes()
            except OSError:
                self._send(500, b"Installer page unavailable", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")

        def do_POST(self) -> None:
            if self.path != "/install" or not self._valid_token():
                status = 410 if time.monotonic() > expiry or completed.is_set() else 403
                self._json(status, {"error": "پیوند نصب نامعتبر یا منقضی شده است."})
                return
            if not _same_origin(self.headers.get("Origin", ""), self.headers.get("Host", ""), base_url):
                self._json(403, {"error": "درخواست نصب از مبدأ معتبر ارسال نشده است."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._json(400, {"error": "طول درخواست معتبر نیست."})
                return
            if not 1 <= length <= _MAX_BODY_BYTES:
                self._json(413, {"error": "اندازهٔ درخواست از حد مجاز بیشتر است."})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                values = _read_config(payload)
                _write_environment(project_dir, values)
            except SetupError as exc:
                self._json(400, {"error": str(exc)})
                return
            except FileExistsError:
                self._json(409, {"error": "فایل .env از قبل وجود دارد و بازنویسی نشد."})
                return
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._json(400, {"error": "درخواست JSON معتبر نیست."})
                return
            except OSError as exc:
                self._json(500, {"error": f"ساخت فایل تنظیمات انجام نشد ({type(exc).__name__})."})
                return
            completed.set()
            self._json(201, {"ok": True, "message": "فایل .env امن ساخته شد. پس از اطمینان از نصب وابستگی‌ها، python main.py را برای اجرای آزمایشی در همین پوشه اجرا کنید؛ برای اجرای ماندگار، راهنمای systemd را کامل کنید."})
            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    class LimitedInstallerServer(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 16

        _connection_slots = threading.BoundedSemaphore(16)

        def process_request(self, request, client_address) -> None:
            if not self._connection_slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                self._connection_slots.release()
                raise

        def process_request_thread(self, request, client_address) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._connection_slots.release()

    try:
        server = LimitedInstallerServer((bind_host, port), SetupHandler)
    except OSError as exc:
        raise SystemExit(f"پورت نصب‌گر باز نشد ({type(exc).__name__}).") from None
    server.daemon_threads = True
    if cert_path:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(certfile=cert_path, keyfile=key_path)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        except (OSError, ssl.SSLError) as exc:
            server.server_close()
            raise SystemExit(f"TLS نصب‌گر آماده نشد ({type(exc).__name__}).") from None

    base_url = os.getenv("INSTALLER_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if base_url:
        try:
            parsed_base = urlsplit(base_url)
            parsed_base.port
        except ValueError:
            server.server_close()
            raise SystemExit("INSTALLER_PUBLIC_BASE_URL معتبر نیست.") from None
        if parsed_base.scheme not in {"http", "https"} or not parsed_base.hostname or parsed_base.username or parsed_base.password or parsed_base.path or parsed_base.query or parsed_base.fragment:
            server.server_close()
            raise SystemExit("INSTALLER_PUBLIC_BASE_URL باید فقط scheme، دامنه و پورت داشته باشد.")
        base_host_is_loopback = False
        try:
            base_host_is_loopback = ipaddress.ip_address(parsed_base.hostname).is_loopback
        except ValueError:
            base_host_is_loopback = parsed_base.hostname.lower() == "localhost"
        if parsed_base.scheme != "https" and not base_host_is_loopback:
            server.server_close()
            raise SystemExit("لینک نصب عمومی باید HTTPS باشد؛ HTTP فقط برای loopback مجاز است.")
        try:
            parsed_base.port
        except ValueError:
            server.server_close()
            raise SystemExit("پورت INSTALLER_PUBLIC_BASE_URL معتبر نیست.") from None
        base_url = parsed_base.geturl()
    else:
        if not is_loopback:
            server.server_close()
            raise SystemExit("برای bind عمومی، INSTALLER_PUBLIC_BASE_URL با HTTPS دامنهٔ نصب را تنظیم کنید.")
        scheme = "https" if cert_path else "http"
        host_for_link = "127.0.0.1" if bind_host in {"0.0.0.0", "::"} else bind_host
        if ":" in host_for_link:
            host_for_link = f"[{host_for_link}]"
        base_url = f"{scheme}://{host_for_link}:{port}"
    link = f"{base_url}/#{token}"

    def stop_when_expired() -> None:
        remaining = max(0, expiry - time.monotonic())
        if not completed.wait(remaining):
            server.shutdown()

    timer = threading.Thread(target=stop_when_expired, name="installer-expiry", daemon=True)
    timer.start()
    print(f"One-time installer link (expires in 15 minutes): {link}", flush=True)
    if base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost"):
        print("For a remote server, use an SSH tunnel or set INSTALLER_PUBLIC_BASE_URL behind a TLS reverse proxy.", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    if completed.is_set():
        print("Installer completed; the one-time link is disabled.", flush=True)
    else:
        print("Installer link expired; run setup.py to create a fresh temporary link.", flush=True)
