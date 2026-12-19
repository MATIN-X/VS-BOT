from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ContentTypeError, web
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .bale import BaleApiError, BaleClient
from .config import Settings
from .db import Database
from .panels import PanelError, ProvisionRequest, provisioner_for
from .referrals import normalize_iranian_iban
from .security import SecretBox
from .web_auth import validate_miniapp_init_data, validate_telegram_login


log = logging.getLogger(__name__)
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_SESSION_COOKIE = "vpnshop_session"
_CSRF_COOKIE = "vpnshop_csrf"
_SESSION_SECONDS = 12 * 60 * 60


class WebDependencies:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        secret_box: SecretBox,
        bot: Bot,
        bale_client: BaleClient | None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.secret_box = secret_box
        self.bot = bot
        self.bale_client = bale_client
        self._rate_lock = asyncio.Lock()
        self._rate_buckets: dict[str, deque[float]] = defaultdict(deque)
        self._channel_cache: dict[int, tuple[float, bool]] = {}

    async def channel_member(self, user_id: int) -> bool:
        if not self.settings.required_channel_id:
            return True
        now = time.monotonic()
        cached = self._channel_cache.get(user_id)
        if cached and now - cached[0] < 60:
            return cached[1]
        try:
            member = await self.bot.get_chat_member(self.settings.required_channel_id, user_id)
            status = str(member.status)
            allowed = status in {"creator", "administrator", "member"} or (
                status == "restricted" and bool(getattr(member, "is_member", False))
            )
        except Exception:
            log.warning("Could not verify required channel membership for web user %s", user_id)
            allowed = False
        self._channel_cache[user_id] = (now, allowed)
        if len(self._channel_cache) > 10_000:
            self._channel_cache.clear()
        return allowed

    async def allow_request(self, request: web.Request) -> bool:
        peer = request.remote or "unknown"
        try:
            if ipaddress.ip_address(peer).is_loopback:
                # Reverse proxies append the address of their peer; use the last
                # entry so a client-supplied leading value cannot bypass limits.
                forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
                if forwarded:
                    peer = str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
        now = time.monotonic()
        async with self._rate_lock:
            bucket = self._rate_buckets[peer]
            while bucket and now - bucket[0] > 60:
                bucket.popleft()
            if len(bucket) >= 240:
                return False
            bucket.append(now)
            if len(self._rate_buckets) > 4096:
                stale = [key for key, values in self._rate_buckets.items() if not values or now - values[-1] > 600]
                for key in stale:
                    self._rate_buckets.pop(key, None)
                while len(self._rate_buckets) > 4096:
                    self._rate_buckets.pop(next(iter(self._rate_buckets)))
            return True


@web.middleware
async def _security_headers(request: web.Request, handler):
    deps: WebDependencies = request.app["deps"]
    if not await deps.allow_request(request):
        response = web.json_response({"error": "rate_limited"}, status=429)
    elif (
        deps.settings.required_channel_id
        and request.path.startswith("/api/")
        and request.path not in {"/api/config", "/api/auth/login", "/api/auth/miniapp", "/api/me"}
        and (user_id := _user_id(request, deps)) is not None
        and not await deps.channel_member(user_id)
    ):
        response = web.json_response(
            {"error": "channel_required", "channel_url": deps.settings.required_channel_url}, status=403
        )
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        except Exception as exc:
            log.error("Web route failed: route=%s exception=%s", request.path, type(exc).__name__)
            response = web.json_response({"error": "internal_error"}, status=500)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; "
        "img-src 'self' data: https://t.me https://cdn4.telesco.pe; connect-src 'self'; "
        "frame-src https://oauth.telegram.org https://telegram.org; base-uri 'none'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; form-action 'self'"
    )
    if request.path.startswith("/api/") or request.path in {"/", "/miniapp", "/admin"}:
        response.headers["Cache-Control"] = "no-store"
    return response


def _origin_ok(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc.lower() == request.host.lower()


async def _body(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > 64 * 1024:
        raise web.HTTPRequestEntityTooLarge(max_size=64 * 1024, actual_size=request.content_length)
    try:
        data = await request.json(loads=json.loads)
    except (ContentTypeError, json.JSONDecodeError, UnicodeDecodeError, web.HTTPBadRequest, ValueError):
        raise web.HTTPBadRequest(text="درخواست JSON معتبر نیست.") from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="بدنهٔ درخواست باید شیء JSON باشد.")
    return data


def _set_session(response: web.StreamResponse, deps: WebDependencies, user_id: int) -> None:
    csrf = secrets.token_urlsafe(32)
    token = deps.secret_box.encrypt(json.dumps({"uid": user_id, "exp": int(time.time()) + _SESSION_SECONDS}, separators=(",", ":")))
    response.set_cookie(
        _SESSION_COOKIE, token, max_age=_SESSION_SECONDS, httponly=True,
        secure=True, samesite="Strict", path="/",
    )
    response.set_cookie(
        _CSRF_COOKIE, csrf, max_age=_SESSION_SECONDS, httponly=False,
        secure=True, samesite="Strict", path="/",
    )


def _user_id(request: web.Request, deps: WebDependencies) -> int | None:
    token = request.cookies.get(_SESSION_COOKIE, "")
    if not token or len(token) > 2048:
        return None
    try:
        payload = json.loads(deps.secret_box.decrypt(token))
        value = payload.get("uid")
        expiry = payload.get("exp")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        if isinstance(expiry, bool) or not isinstance(expiry, int) or expiry < int(time.time()):
            return None
        return value
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _csrf_ok(request: web.Request) -> bool:
    cookie = request.cookies.get(_CSRF_COOKIE, "")
    header = request.headers.get("X-CSRF-Token", "")
    return bool(cookie and header and hmac.compare_digest(cookie, header))


def _require_user(request: web.Request, deps: WebDependencies) -> int:
    if not _origin_ok(request) or not _csrf_ok(request):
        raise web.HTTPForbidden(text="درخواست معتبر نیست.")
    user_id = _user_id(request, deps)
    if user_id is None:
        raise web.HTTPUnauthorized(text="ابتدا با تلگرام وارد شوید.")
    return user_id


def _require_finance(request: web.Request, deps: WebDependencies) -> int:
    user_id = _require_user(request, deps)
    if user_id not in deps.settings.ids_for_role("finance"):
        raise web.HTTPForbidden(text="اجازهٔ دسترسی ندارید.")
    return user_id


def _private_json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


async def _page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(_WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def _static(request: web.Request) -> web.FileResponse:
    name = request.match_info["asset"]
    if name not in {"app.js", "style.css"}:
        raise web.HTTPNotFound()
    return web.FileResponse(_WEB_DIR / name, headers={"Cache-Control": "public, max-age=300"})


async def _api_config(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    return _private_json({
        "telegram_bot_username": deps.settings.telegram_bot_username,
        "bale_enabled": deps.bale_client is not None,
        "manual_enabled": bool(deps.settings.payment_instructions)
        and not deps.settings.payment_instructions.startswith("Please configure"),
        "phone_verification_required": deps.settings.phone_verification_required,
        "required_channel_url": deps.settings.required_channel_url,
        "csrf_cookie": _CSRF_COOKIE,
    })


async def _auth_miniapp(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    if not _origin_ok(request):
        raise web.HTTPForbidden(text="مبدأ درخواست معتبر نیست.")
    payload = await _body(request)
    user = validate_miniapp_init_data(str(payload.get("init_data") or ""), deps.settings.bot_token)
    if user is None:
        raise web.HTTPUnauthorized(text="اطلاعات ورود تلگرام معتبر یا تازه نیست.")
    user_id = int(user["id"])
    await deps.db.upsert_user(user_id, str(user.get("username") or "")[:64] or None)
    referral_code = payload.get("referral_code")
    if isinstance(referral_code, str) and len(referral_code) <= 32:
        await deps.db.attribute_referral(user_id, referral_code)
    response = _private_json({"ok": True})
    _set_session(response, deps, user_id)
    return response


async def _auth_login_widget(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    if not _origin_ok(request):
        raise web.HTTPForbidden(text="مبدأ درخواست معتبر نیست.")
    if not deps.settings.telegram_bot_username:
        raise web.HTTPServiceUnavailable(text="ورود وب هنوز تنظیم نشده است.")
    payload = await _body(request)
    referral_code = payload.get("referral_code")
    login_payload = {key: value for key, value in payload.items() if key != "referral_code"}
    user = validate_telegram_login(login_payload, deps.settings.bot_token)
    if user is None:
        raise web.HTTPUnauthorized(text="اطلاعات ورود تلگرام معتبر یا تازه نیست.")
    user_id = int(user["id"])
    await deps.db.upsert_user(user_id, user.get("username"))
    if isinstance(referral_code, str) and len(referral_code) <= 32:
        await deps.db.attribute_referral(user_id, referral_code)
    response = _private_json({"ok": True})
    _set_session(response, deps, user_id)
    return response


async def _logout(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    _require_user(request, deps)
    response = _private_json({"ok": True})
    response.del_cookie(_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
    response.del_cookie(_CSRF_COOKIE, path="/", secure=True, httponly=False, samesite="Strict")
    return response


async def _me(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _user_id(request, deps)
    if user_id is None:
        raise web.HTTPUnauthorized(text="ابتدا با تلگرام وارد شوید.")
    return _private_json({
        "user_id": user_id,
        "phone_verified": await deps.db.has_verified_phone(user_id),
        "is_finance": user_id in deps.settings.ids_for_role("finance"),
        "is_technical": user_id in deps.settings.ids_for_role("technical"),
        "reseller": await deps.db.reseller_status(user_id),
        "payout_requests": await deps.db.reseller_payout_requests(user_id=user_id),
        "channel_required": bool(deps.settings.required_channel_id),
        "channel_member": await deps.channel_member(user_id),
        "channel_url": deps.settings.required_channel_url,
    })


async def _plans(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    plans = await deps.db.list_plans()
    available = [
        {
            "id": int(plan["id"]), "name": plan["name"],
            "description": plan["description"], "price_toman": int(plan["price_toman"]),
            "pricing_mode": plan["pricing_mode"], "duration_days": int(plan["duration_days"]),
            "data_limit_gb": int(plan["data_limit_gb"]),
            "pricing_tiers": plan.get("pricing_tiers", []),
            "available": int(plan.get("stock") or 0) > 0 if plan["provider_key"] == "inventory" else True,
        }
        for plan in plans
        if plan["provider_key"] != "inventory" or int(plan.get("stock") or 0) > 0
    ]
    return _private_json({"plans": available})


async def _orders(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _user_id(request, deps)
    if user_id is None:
        raise web.HTTPUnauthorized(text="ابتدا با تلگرام وارد شوید.")
    return _private_json({"orders": await deps.db.my_orders(user_id)})


async def _services(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _user_id(request, deps)
    if user_id is None:
        raise web.HTTPUnauthorized(text="ابتدا با تلگرام وارد شوید.")
    services = []
    for row in await deps.db.my_services(user_id):
        try:
            link = deps.secret_box.decrypt(str(row["ciphertext"]))
        except ValueError:
            log.error("Could not decrypt service for user %s order %s", user_id, row["order_id"])
            continue
        services.append({
            "order_id": int(row["order_id"]), "plan_name": row["plan_name"],
            "amount_toman": int(row["amount_toman"]), "created_at": row["created_at"],
            "link": link,
        })
    return _private_json({"services": services})


async def _new_order(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    payload = await _body(request)
    plan_id = payload.get("plan_id")
    requested_gb = payload.get("requested_gb")
    expected_rate = payload.get("expected_volume_rate_toman")
    coupon_code = payload.get("coupon_code")
    if isinstance(plan_id, bool) or not isinstance(plan_id, int) or plan_id <= 0:
        raise web.HTTPBadRequest(text="پلن انتخابی معتبر نیست.")
    if requested_gb is not None and (isinstance(requested_gb, bool) or not isinstance(requested_gb, int) or not 1 <= requested_gb <= 1_000_000):
        raise web.HTTPBadRequest(text="حجم سرویس معتبر نیست.")
    if expected_rate is not None and (
        isinstance(expected_rate, bool) or not isinstance(expected_rate, int) or expected_rate <= 0 or requested_gb is None
    ):
        raise web.HTTPBadRequest(text="نرخ هر گیگابایت معتبر نیست.")
    if coupon_code is not None and (not isinstance(coupon_code, str) or len(coupon_code) > 32):
        raise web.HTTPBadRequest(text="کد تخفیف معتبر نیست.")
    method = str(payload.get("payment_method") or "manual")
    if method not in {"manual", "bale"}:
        raise web.HTTPBadRequest(text="روش پرداخت معتبر نیست.")
    if method == "manual" and (not deps.settings.payment_instructions or deps.settings.payment_instructions.startswith("Please configure")):
        raise web.HTTPServiceUnavailable(text="پرداخت دستی هنوز تنظیم نشده است.")
    if method == "bale":
        if deps.bale_client is None:
            raise web.HTTPServiceUnavailable(text="پرداخت بله فعال نیست.")
        if await deps.db.bale_user_for_telegram_user(user_id) is None:
            raise web.HTTPConflict(text="ابتدا حساب بله را با دستور /baleconnect در ربات تلگرام متصل کنید.")
    status, order = await deps.db.create_order(
        user_id, plan_id, deps.settings.order_ttl_minutes,
        coupon_code=coupon_code,
        requested_gb=requested_gb,
        expected_volume_rate_toman=expected_rate,
        require_verified_phone=deps.settings.phone_verification_required,
    )
    if status != "created" or order is None:
        messages = {
            "phone_required": "برای خرید، ابتدا شمارهٔ خود را از دکمهٔ تأیید شماره در ربات تلگرام ارسال کنید.",
            "price_changed": "تعرفه در همین لحظه تغییر کرده است. صفحه را تازه‌سازی و مبلغ جدید را بررسی کنید.",
            "plan_unavailable": "این پلن در دسترس نیست.", "out_of_stock": "موجودی این پلن تمام شده است.",
            "volume_required": "برای این سرویس باید حجم انتخاب شود.", "invalid_volume": "حجم انتخابی معتبر نیست.",
            "volume_not_applicable": "این پلن ثابت است و حجم دلخواه نمی‌پذیرد.",
            "existing": "برای این حساب یک سفارش باز وجود دارد.", "invalid_coupon": "کد تخفیف معتبر نیست.",
            "coupon_expired": "کد تخفیف منقضی شده است.", "coupon_used": "کد تخفیف قبلاً مصرف شده است.",
            "coupon_exhausted": "ظرفیت کد تخفیف تمام شده است.", "coupon_not_applicable": "تخفیف روی مبلغ سفارش قابل اعمال نیست.",
        }
        raise web.HTTPConflict(text=messages.get(status, "ثبت سفارش انجام نشد."))
    if method == "manual":
        return _private_json({
            "order_id": int(order["id"]), "status": "awaiting_payment",
            "amount_toman": int(order["amount_toman"]),
            "payment_instructions": deps.settings.payment_instructions,
            "cardholder": deps.settings.payment_cardholder,
            "expires_at": order["expires_at"],
        }, status=201)
    result = await _issue_bale_invoice(deps, int(order["id"]), user_id)
    if result[0] != "ok":
        manual_enabled = bool(deps.settings.payment_instructions) and not deps.settings.payment_instructions.startswith("Please configure")
        return _private_json({
            "order_id": int(order["id"]), "status": "awaiting_payment",
            "amount_toman": int(order["amount_toman"]), "error": result[1],
            "can_switch_to_manual": manual_enabled,
            "payment_instructions": deps.settings.payment_instructions if manual_enabled else None,
            "cardholder": deps.settings.payment_cardholder if manual_enabled else None,
        }, status=201)
    return _private_json({
        "order_id": int(order["id"]), "status": "awaiting_payment",
        "amount_toman": int(order["amount_toman"]), "message": "صورتحساب بله به حساب متصل‌شده ارسال شد.",
    }, status=201)


async def _issue_bale_invoice(deps: WebDependencies, order_id: int, user_id: int) -> tuple[str, str]:
    if deps.bale_client is None:
        return "unavailable", "پرداخت بله فعال نیست."
    payload = secrets.token_urlsafe(24)
    payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    status, intent = await deps.db.create_bale_payment_intent(order_id, user_id, payload, payload_hash)
    if status != "created" or intent is None:
        if status == "amount_too_large":
            return status, "مبلغ از سقف بله بیشتر است؛ روش کارت‌به‌کارت را انتخاب کنید."
        return status, "ساخت صورتحساب بله انجام نشد."
    try:
        await deps.bale_client.send_invoice(
            chat_id=int(intent["bale_user_id"]), title=str(intent["plan_name"]),
            description=f"سفارش VPN شماره {order_id}", payload=str(intent["payload"]),
            amount_irr=int(intent["amount_irr"]),
        )
    except (BaleApiError, ValueError):
        log.warning("Could not send Bale invoice for web order %s", order_id)
        return "send_failed", "ارسال صورتحساب بله انجام نشد."
    return "ok", ""


async def _change_payment_method(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    payload = await _body(request)
    method = str(payload.get("payment_method") or "")
    try:
        order_id = int(request.match_info["order_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شماره سفارش معتبر نیست.") from None
    if method == "manual":
        if not deps.settings.payment_instructions or deps.settings.payment_instructions.startswith("Please configure"):
            raise web.HTTPServiceUnavailable(text="پرداخت دستی هنوز تنظیم نشده است.")
        if not await deps.db.choose_manual_payment(order_id, user_id):
            raise web.HTTPConflict(text="روش پرداخت این سفارش دیگر قابل تغییر نیست.")
        return _private_json({"ok": True, "payment_instructions": deps.settings.payment_instructions,
                              "cardholder": deps.settings.payment_cardholder})
    if method == "bale":
        if deps.bale_client is None:
            raise web.HTTPServiceUnavailable(text="پرداخت بله فعال نیست.")
        if await deps.db.bale_user_for_telegram_user(user_id) is None:
            raise web.HTTPConflict(text="ابتدا حساب بله را با دستور /baleconnect در ربات تلگرام متصل کنید.")
        status, message = await _issue_bale_invoice(deps, order_id, user_id)
        if status != "ok":
            raise web.HTTPConflict(text=message)
        return _private_json({"ok": True, "message": "صورتحساب بله دوباره فرستاده شد."})
    raise web.HTTPBadRequest(text="روش پرداخت معتبر نیست.")


async def _submit_web_receipt(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    payload = await _body(request)
    receipt = payload.get("reference")
    try:
        order_id = int(request.match_info["order_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شماره سفارش معتبر نیست.") from None
    if not isinstance(receipt, str) or not receipt.strip() or len(receipt.strip()) > 500:
        raise web.HTTPBadRequest(text="کد پیگیری باید ۱ تا ۵۰۰ نویسه باشد.")
    awaiting = await deps.db.awaiting_order(user_id)
    if not awaiting or int(awaiting["id"]) != order_id:
        raise web.HTTPConflict(text="این سفارش دیگر منتظر رسید نیست.")
    result = await deps.db.submit_receipt(order_id, user_id, "text", deps.secret_box.encrypt(receipt.strip()))
    if result != "submitted":
        text = "برای رسید دستی ابتدا روش کارت‌به‌کارت را انتخاب کنید." if result == "payment_method_bale" else "این سفارش دیگر منتظر رسید نیست."
        raise web.HTTPConflict(text=text)
    order = await deps.db.order_for_admin(order_id)
    if order:
        username = f"@{order['username']}" if order.get("username") else "ثبت‌نشده"
        notice = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧾 مشاهده رسید", callback_data=f"order:show:{order_id}")],
            [InlineKeyboardButton(text="✅ تأیید و تحویل", callback_data=f"order:approve:{order_id}"),
             InlineKeyboardButton(text="❌ رد رسید", callback_data=f"order:reject:{order_id}")],
        ])
        for admin_id in deps.settings.ids_for_role("finance"):
            try:
                await deps.bot.send_message(
                    admin_id,
                    f"رسید وب سفارش #{order_id}\nکاربر: {username} ({user_id})\n"
                    f"پلن: {order['plan_name']}\nمبلغ: {int(order['amount_toman']):,} تومان",
                    reply_markup=notice,
                )
            except Exception:
                log.warning("Could not notify finance about web receipt for order %s", order_id)
    return _private_json({"ok": True, "status": "pending_review"})


async def _admin_summary(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    _require_finance(request, deps)
    orders = await deps.db.pending_orders(50)
    review_rows = []
    for order in orders:
        detail = await deps.db.order_for_admin(int(order["id"]))
        if not detail:
            continue
        receipt_reference = None
        if detail.get("receipt_kind") == "text" and detail.get("receipt_ciphertext"):
            try:
                receipt_reference = deps.secret_box.decrypt(str(detail["receipt_ciphertext"]))[:500]
            except ValueError:
                log.error("Could not decrypt admin receipt for order %s", detail["id"])
        review_rows.append({
            **order,
            "receipt_kind": detail.get("receipt_kind"),
            "receipt_reference": receipt_reference,
            "bale_payment_state": detail.get("bale_payment_state"),
            "bale_telegram_charge_id": detail.get("bale_telegram_charge_id"),
            "bale_paid_at": detail.get("bale_paid_at"),
        })
    payout_requests = await deps.db.reseller_payout_requests(limit=500)
    for payout in payout_requests:
        ciphertext = payout.pop("iban_ciphertext", None)
        if payout.get("status") in {"pending", "approved"} and ciphertext:
            try:
                payout["iban"] = deps.secret_box.decrypt(str(ciphertext))
            except ValueError:
                payout["iban"] = None
                log.error("Could not decrypt reseller payout request %s", payout.get("id"))
        else:
            payout["iban"] = None
    return _private_json({
        "stats": await deps.db.stats(),
        "orders": review_rows,
        "reseller_applications": await deps.db.reseller_applications(100),
        "active_resellers": await deps.db.active_resellers(200),
        "reseller_payout_requests": payout_requests,
        "plan_options": [
            {"id": plan["id"], "name": plan["name"]}
            for plan in await deps.db.list_plans()
        ],
    })


async def _apply_reseller(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    status = await deps.db.request_reseller(user_id)
    if status == "submitted":
        for admin_id in deps.settings.ids_for_role("finance"):
            try:
                await deps.bot.send_message(
                    admin_id,
                    f"درخواست نمایندگی تازه از حساب تلگرام {user_id}. برای بررسی، /resellerrequests را بزنید.",
                )
            except Exception:
                log.warning("Could not notify finance about reseller application %s", user_id)
    if status in {"submitted", "already_pending", "already_active"}:
        return _private_json({"status": status})
    raise web.HTTPConflict(text="ثبت درخواست نمایندگی انجام نشد.")


async def _request_reseller_payout(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    payload = await _body(request)
    raw_iban = payload.get("iban")
    if not isinstance(raw_iban, str) or len(raw_iban) > 64:
        raise web.HTTPBadRequest(text="شماره شبا معتبر نیست.")
    try:
        iban = normalize_iranian_iban(raw_iban)
    except ValueError:
        raise web.HTTPBadRequest(text="شماره شبا یا رقم کنترلی آن معتبر نیست.") from None
    result, info = await deps.db.request_reseller_payout(user_id, deps.secret_box.encrypt(iban))
    if result == "created" and info:
        for admin_id in deps.settings.ids_for_role("finance"):
            try:
                await deps.bot.send_message(
                    admin_id,
                    f"درخواست تسویهٔ نماینده #{info['id']} از حساب {user_id} به مبلغ {int(info['amount_toman']):,} تومان ثبت شد. در داشبورد مالی بررسی کنید.",
                )
            except Exception:
                log.warning("Could not notify finance about reseller payout %s", info["id"])
        return _private_json({"status": result, **info})
    if result == "no_balance":
        raise web.HTTPConflict(text="موجودی قابل تسویه ندارید.")
    if result == "request_exists":
        raise web.HTTPConflict(text="یک درخواست تسویهٔ باز دارید؛ ابتدا نتیجهٔ آن را پیگیری کنید.")
    raise web.HTTPForbidden(text="این امکان فقط برای نمایندهٔ فعال در دسترس است.")


async def _attribute_reseller_referral(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    user_id = _require_user(request, deps)
    payload = await _body(request)
    referral_code = payload.get("referral_code")
    if not isinstance(referral_code, str) or len(referral_code) > 32:
        raise web.HTTPBadRequest(text="کد معرفی معتبر نیست.")
    status = await deps.db.attribute_referral(user_id, referral_code)
    return _private_json({"status": status})


async def _approve_reseller(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    payload = await _body(request)
    percent = payload.get("discount_percent")
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ کاربر معتبر نیست.") from None
    if isinstance(percent, bool) or not isinstance(percent, int) or not 1 <= percent <= 90:
        raise web.HTTPBadRequest(text="درصد تخفیف باید بین ۱ تا ۹۰ باشد.")
    if not await deps.db.approve_reseller_application(user_id, admin_id, percent):
        raise web.HTTPConflict(text="درخواست نمایندگی دیگر در انتظار بررسی نیست.")
    try:
        await deps.bot.send_message(user_id, f"درخواست نمایندگی شما تأیید شد. تخفیف پایهٔ نمایندگی: {percent}٪.")
    except Exception:
        log.info("Reseller approval notification did not reach user %s", user_id)
    return _private_json({"ok": True})


async def _reject_reseller(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ کاربر معتبر نیست.") from None
    if not await deps.db.reject_reseller_application(user_id, admin_id):
        raise web.HTTPConflict(text="درخواست نمایندگی دیگر در انتظار بررسی نیست.")
    try:
        await deps.bot.send_message(user_id, "درخواست نمایندگی شما این‌بار تأیید نشد. برای اطلاعات بیشتر با پشتیبانی تماس بگیرید.")
    except Exception:
        log.info("Reseller rejection notification did not reach user %s", user_id)
    return _private_json({"ok": True})


async def _set_reseller_discount(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ کاربر معتبر نیست.") from None
    payload = await _body(request)
    percent = payload.get("discount_percent")
    plan_id = payload.get("plan_id")
    if plan_id is not None and (isinstance(plan_id, bool) or not isinstance(plan_id, int) or plan_id <= 0):
        raise web.HTTPBadRequest(text="شناسهٔ پلن معتبر نیست.")
    minimum_percent = 1 if plan_id is None else 0
    if isinstance(percent, bool) or not isinstance(percent, int) or not minimum_percent <= percent <= 90:
        raise web.HTTPBadRequest(text=f"درصد تخفیف باید بین {minimum_percent} تا ۹۰ باشد.")
    try:
        if plan_id is None:
            changed = await deps.db.set_reseller_discount(user_id, percent, admin_id)
        else:
            changed = await deps.db.set_reseller_plan_discount(user_id, plan_id, percent, admin_id)
    except ValueError:
        raise web.HTTPBadRequest(text="درصد تخفیف معتبر نیست.") from None
    if not changed:
        raise web.HTTPConflict(text="نمایندهٔ فعال یا پلن پیدا نشد.")
    return _private_json({"ok": True})


async def _set_reseller_commission(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ کاربر معتبر نیست.") from None
    payload = await _body(request)
    percent = payload.get("commission_percent")
    if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 90:
        raise web.HTTPBadRequest(text="درصد پورسانت باید بین صفر تا ۹۰ باشد.")
    if not await deps.db.set_reseller_commission(user_id, percent, admin_id):
        raise web.HTTPConflict(text="نمایندهٔ فعالی برای این حساب پیدا نشد.")
    return _private_json({"ok": True})


async def _review_reseller_payout(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        request_id = int(request.match_info["request_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ درخواست معتبر نیست.") from None
    action = request.match_info["action"]
    if action not in {"approve", "reject", "paid"}:
        raise web.HTTPBadRequest(text="عملیات تسویه معتبر نیست.")
    requests = await deps.db.reseller_payout_requests(limit=500)
    payout = next((item for item in requests if int(item["id"]) == request_id), None)
    if payout is None or not await deps.db.review_reseller_payout(request_id, admin_id, action):
        raise web.HTTPConflict(text="درخواست تسویه پیدا نشد یا وضعیت آن تغییر کرده است.")
    updated_status = {
        "approve": "تأیید شد و منتظر واریز است",
        "reject": "رد شد",
        "paid": "پرداخت‌شده ثبت شد",
    }[action]
    try:
        await deps.bot.send_message(
            int(payout["reseller_user_id"]),
            f"وضعیت درخواست تسویهٔ #{request_id}: {updated_status}.",
        )
    except Exception:
        log.info("Payout notification did not reach reseller for request %s", request_id)
    return _private_json({"ok": True})


async def _disable_reseller(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شناسهٔ کاربر معتبر نیست.") from None
    if not await deps.db.disable_reseller(user_id, admin_id):
        raise web.HTTPConflict(text="نمایندهٔ فعالی برای این حساب پیدا نشد.")
    return _private_json({"ok": True})


async def _admin_approve(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        order_id = int(request.match_info["order_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شماره سفارش معتبر نیست.") from None
    pending = await deps.db.order_for_admin(order_id)
    if not pending or pending["status"] != "pending_review":
        raise web.HTTPConflict(text="این سفارش دیگر در صف بررسی نیست.")
    if pending["provider_key"] == "inventory":
        order = await deps.db.approve_order(order_id, admin_id)
        if not order:
            raise web.HTTPConflict(text="سفارش یا موجودی دیگر در دسترس نیست.")
        service = deps.secret_box.decrypt(str(order["ciphertext"]))
        plan_name = str(order["plan_name"])
        buyer_id = int(order["user_id"])
    else:
        panel_order = await deps.db.claim_panel_order(order_id, admin_id)
        if not panel_order:
            raise web.HTTPConflict(text="سفارش در حال ساخت است یا قبلاً پردازش شده.")
        try:
            panel = provisioner_for(str(panel_order["provider_key"]), deps.settings.panel_configs)
            created = await panel.provision(ProvisionRequest(
                order_id=order_id, username=str(panel_order["panel_username"]),
                duration_days=int(panel_order["duration_days"]), data_limit_gb=int(panel_order["data_limit_gb"]),
            ))
            if not created.link or len(created.link) > 3000 or "\x00" in created.link:
                raise PanelError("service_link_invalid")
            order = await deps.db.complete_panel_order(order_id, admin_id, deps.secret_box.encrypt(created.link))
            if not order:
                await deps.db.fail_panel_order(order_id, "completion_conflict")
                raise web.HTTPConflict(text="ساخت انجام شد اما ثبت سفارش کامل نشد؛ سفارش را دوباره بررسی کنید.")
            service = created.link
            plan_name = str(order["plan_name"])
            buyer_id = int(order["user_id"])
        except PanelError as exc:
            await deps.db.fail_panel_order(order_id, exc.code)
            raise web.HTTPBadGateway(text="ساخت سرویس در پنل انجام نشد؛ تنظیمات را بررسی کنید.") from None
        except web.HTTPException:
            raise
        except Exception as exc:
            await deps.db.fail_panel_order(order_id, "internal_error")
            log.error("Unexpected web panel provisioning failure: order=%s exception=%s", order_id, type(exc).__name__)
            raise web.HTTPBadGateway(text="ساخت سرویس در پنل انجام نشد؛ خطای داخلی ثبت شد.") from None
    try:
        await deps.bot.send_message(buyer_id, f"پرداخت سفارش #{order_id} تأیید شد.\nپلن: {plan_name}\n\n{service}")
    except Exception:
        log.warning("Could not send web-approved service to user for order %s", order_id)
    return _private_json({"ok": True, "status": "paid"})


async def _admin_reject(request: web.Request) -> web.Response:
    deps: WebDependencies = request.app["deps"]
    admin_id = _require_finance(request, deps)
    try:
        order_id = int(request.match_info["order_id"])
    except ValueError:
        raise web.HTTPBadRequest(text="شماره سفارش معتبر نیست.") from None
    order = await deps.db.reject_order(order_id, admin_id)
    if not order:
        detail = await deps.db.order_for_admin(order_id)
        if detail and detail.get("payment_method") == "bale" and detail.get("status") == "pending_review":
            raise web.HTTPConflict(text="این سفارش با بله پرداخت شده است و رد مالی تا زمان پشتیبانی بازپرداخت غیرفعال است.")
        raise web.HTTPConflict(text="این سفارش دیگر قابل رد نیست.")
    try:
        await deps.bot.send_message(int(order["user_id"]), f"رسید سفارش #{order_id} تأیید نشد. برای پیگیری با پشتیبانی تماس بگیرید.")
    except Exception:
        log.warning("Could not notify buyer about rejected web order %s", order_id)
    return _private_json({"ok": True, "status": "rejected"})


def create_web_app(
    settings: Settings, db: Database, secret_box: SecretBox, bot: Bot,
    bale_client: BaleClient | None = None,
) -> web.Application:
    app = web.Application(client_max_size=2 * 1024 * 1024, middlewares=[_security_headers])
    app["deps"] = WebDependencies(settings, db, secret_box, bot, bale_client)
    app.router.add_get("/", _page)
    app.router.add_get("/miniapp", _page)
    app.router.add_get("/admin", _page)
    app.router.add_get("/static/{asset}", _static)
    app.router.add_get("/api/config", _api_config)
    app.router.add_post("/api/auth/miniapp", _auth_miniapp)
    app.router.add_post("/api/auth/login", _auth_login_widget)
    app.router.add_post("/api/logout", _logout)
    app.router.add_get("/api/me", _me)
    app.router.add_get("/api/plans", _plans)
    app.router.add_get("/api/orders", _orders)
    app.router.add_post("/api/orders", _new_order)
    app.router.add_post("/api/orders/{order_id}/payment", _change_payment_method)
    app.router.add_post("/api/orders/{order_id}/receipt", _submit_web_receipt)
    app.router.add_get("/api/services", _services)
    app.router.add_get("/api/admin/summary", _admin_summary)
    app.router.add_post("/api/resellers/apply", _apply_reseller)
    app.router.add_post("/api/resellers/payout", _request_reseller_payout)
    app.router.add_post("/api/resellers/referral", _attribute_reseller_referral)
    app.router.add_post("/api/admin/resellers/{user_id}/approve", _approve_reseller)
    app.router.add_post("/api/admin/resellers/{user_id}/reject", _reject_reseller)
    app.router.add_post("/api/admin/resellers/{user_id}/discount", _set_reseller_discount)
    app.router.add_post("/api/admin/resellers/{user_id}/commission", _set_reseller_commission)
    app.router.add_post("/api/admin/resellers/{user_id}/disable", _disable_reseller)
    app.router.add_post("/api/admin/reseller-payouts/{request_id}/{action}", _review_reseller_payout)
    app.router.add_post("/api/admin/orders/{order_id}/approve", _admin_approve)
    app.router.add_post("/api/admin/orders/{order_id}/reject", _admin_reject)
    return app
