from __future__ import annotations

import logging
import hashlib
import re
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from aiogram import Bot, F, Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from .config import Settings
from .bale import BaleApiError, BaleClient
from .db import Database
from .panels import PanelError, ProvisionRequest, provisioner_for
from .pricing import MAX_VOLUME_GB, calculate_volume_price, parse_tier_lines
from .referrals import referral_from_start_payload
from .security import SecretBox


log = logging.getLogger(__name__)

BTN_SHOP = "🛒 خرید اشتراک"
BTN_SERVICES = "📦 سرویس‌های من"
BTN_SUPPORT = "💬 پشتیبانی"
BTN_HELP = "ℹ️ راهنما"
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_URI_PREFIXES = ("vless://", "vmess://", "trojan://", "ss://", "hysteria2://", "hy2://", "tuic://", "wireguard://")


class PlanWizard(StatesGroup):
    name = State()
    description = State()
    price = State()


class VolumePlanWizard(StatesGroup):
    name = State()
    description = State()
    tiers = State()


class StockWizard(StatesGroup):
    lines = State()


class CouponCheckout(StatesGroup):
    choice = State()
    code = State()


class VolumeCheckout(StatesGroup):
    gb = State()


class VolumeRateWizard(StatesGroup):
    lines = State()


class SupportWizard(StatesGroup):
    message = State()


@dataclass(frozen=True, slots=True)
class Dependencies:
    settings: Settings
    db: Database
    secret_box: SecretBox
    bale_client: BaleClient | None = None


def main_keyboard(mini_app_url: str | None = None) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text=BTN_SHOP), KeyboardButton(text=BTN_SERVICES)],
        [KeyboardButton(text=BTN_SUPPORT), KeyboardButton(text=BTN_HELP)],
    ]
    if mini_app_url:
        keyboard.append([KeyboardButton(text="🌐 فروشگاه وب", web_app=WebAppInfo(url=mini_app_url))])
    keyboard.append([KeyboardButton(text="📱 تأیید شماره", request_contact=True)])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="یک گزینه را انتخاب کنید",
    )


def _price(amount: int) -> str:
    return f"{amount:,} تومان"


def _admin_amount_summary(order: dict) -> str:
    amount = int(order["amount_toman"])
    discount = int(order.get("discount_toman") or 0)
    reseller_discount = int(order.get("reseller_discount_toman") or 0)
    volume = order.get("requested_gb")
    rate = order.get("price_per_gb_toman")
    volume_text = (
        f"حجم: {int(volume)} GB · نرخ: {_price(int(rate))}/GB\n"
        if volume is not None and rate is not None
        else ""
    )
    if not discount and not reseller_discount:
        return f"{volume_text}مبلغ: {_price(amount)}"
    lines = [volume_text + f"مبلغ پرداختی: {_price(amount)}"]
    if discount:
        coupon = str(order.get("coupon_code") or "کد تخفیف")
        lines.append(f"قیمت پایه: {_price(amount + discount + reseller_discount)} · تخفیف {coupon}: −{_price(discount)}")
    if reseller_discount:
        if not discount:
            lines.append(f"قیمت پایه: {_price(amount + reseller_discount)}")
        lines.append(f"تخفیف نماینده: −{_price(reseller_discount)}")
    return "\n".join(lines)


def _order_actions(order_id: int, *, allow_reject: bool = True) -> InlineKeyboardMarkup:
    decision_buttons = [InlineKeyboardButton(text="✅ تأیید و تحویل", callback_data=f"order:approve:{order_id}")]
    if allow_reject:
        decision_buttons.append(InlineKeyboardButton(text="❌ رد رسید", callback_data=f"order:reject:{order_id}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧾 مشاهده رسید", callback_data=f"order:show:{order_id}")],
            decision_buttons,
        ]
    )


def _is_admin(user_id: int, settings: Settings) -> bool:
    return user_id in settings.admin_ids


def _has_role(user_id: int, role: str, settings: Settings) -> bool:
    return user_id in settings.ids_for_role(role)


def _is_staff(user_id: int, settings: Settings) -> bool:
    return user_id in settings.staff_ids


async def _has_checkout_phone(
    callback: CallbackQuery, settings: Settings, db: Database
) -> bool:
    if not settings.phone_verification_required or await db.has_verified_phone(callback.from_user.id):
        return True
    await callback.answer("ابتدا شمارهٔ خود را تأیید کنید.", show_alert=True)
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "برای ادامه، دکمهٔ «تأیید شماره» را بزنید و contact متعلق به حساب خودتان را ارسال کنید.",
            reply_markup=main_keyboard(),
        )
    return False


async def _notify_support_admins(
    bot: Bot, settings: Settings, ticket_id: int, user_id: int, body: str
) -> None:
    snippet = body[:2500]
    notice = (
        f"تیکت پشتیبانی #{ticket_id}\n"
        f"کاربر: {user_id}\n\n{snippet}\n\n"
        f"پاسخ: /ticketreply {ticket_id} <متن> · مشاهده: /ticket {ticket_id}"
    )
    for admin_id in settings.ids_for_role("support"):
        try:
            await bot.send_message(admin_id, notice)
        except TelegramAPIError:
            log.warning("Could not notify admin about support ticket %s", ticket_id)


class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._events: dict[int, deque[float]] = defaultdict(deque)

    async def __call__(self, handler, event, data):  # type: ignore[no-untyped-def]
        user = getattr(event, "from_user", None)
        if user is None or _is_staff(user.id, self.settings):
            return await handler(event, data)

        now = time.monotonic()
        events = self._events[user.id]
        cutoff = now - self.settings.rate_limit_window_seconds
        while events and events[0] < cutoff:
            events.popleft()
        if len(events) >= self.settings.rate_limit_count:
            if isinstance(event, Message):
                await event.answer("درخواست‌ها زیاد است؛ چند لحظه صبر کنید.")
            elif isinstance(event, CallbackQuery):
                await event.answer("کمی صبر کنید و دوباره تلاش کنید.", show_alert=False)
            return None
        events.append(now)
        return await handler(event, data)


class PrivateChatMiddleware(BaseMiddleware):
    """Keep purchases, payment receipts, and admin actions out of group chats."""

    async def __call__(self, handler, event, data):  # type: ignore[no-untyped-def]
        if isinstance(event, Message) and event.chat.type != "private":
            await event.answer("برای حفظ حریم خصوصی، ربات را در گفتگوی خصوصی باز کنید.")
            return None
        if isinstance(event, CallbackQuery):
            if event.message is None or event.message.chat.type != "private":
                await event.answer("این عملیات را در گفتگوی خصوصی ربات انجام دهید.", show_alert=True)
                return None
        return await handler(event, data)


class ChannelMembershipMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @staticmethod
    def _is_member(member: object) -> bool:
        status = str(getattr(member, "status", ""))
        return status in {"creator", "administrator", "member"} or (
            status == "restricted" and bool(getattr(member, "is_member", False))
        )

    async def __call__(self, handler, event, data):  # type: ignore[no-untyped-def]
        channel_id = self.settings.required_channel_id
        user = getattr(event, "from_user", None)
        if not channel_id or user is None or _is_staff(user.id, self.settings):
            return await handler(event, data)

        bot = data.get("bot") or getattr(event, "bot", None)
        if bot is None:
            return await self._deny(event, "بررسی عضویت فعلاً در دسترس نیست؛ کمی بعد دوباره تلاش کنید.")
        try:
            member = await bot.get_chat_member(chat_id=channel_id, user_id=user.id)
        except TelegramAPIError:
            log.warning("Channel membership check failed for user %s", user.id)
            return await self._deny(event, "بررسی عضویت فعلاً در دسترس نیست؛ کمی بعد دوباره تلاش کنید.")
        if self._is_member(member):
            return await handler(event, data)

        return await self._deny(event, "برای استفاده از ربات ابتدا در کانال عضو شوید و سپس عضویت را بررسی کنید.")

    async def _deny(self, event, text: str):  # type: ignore[no-untyped-def]
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="عضویت در کانال", url=self.settings.required_channel_url)],
            [InlineKeyboardButton(text="بررسی عضویت", callback_data="channel:check")],
        ])
        if isinstance(event, Message):
            await event.answer(text, reply_markup=keyboard)
        elif isinstance(event, CallbackQuery):
            if isinstance(event.message, Message):
                await event.message.answer(text, reply_markup=keyboard)
            await event.answer("ابتدا عضو کانال شوید.", show_alert=True)
        return None


def _normalize_digits(value: str) -> str:
    return value.translate(_DIGITS).replace(",", "").replace("٬", "").strip()


def _valid_config(value: str) -> bool:
    candidate = value.strip()
    return (
        0 < len(candidate) <= 3000
        and not any(char in candidate for char in "\x00\r\n")
        and candidate.lower().startswith(_URI_PREFIXES)
    )


def _stock_lines(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise ValueError("حداقل یک لینک کانفیگ وارد کنید.")
    if len(lines) > 100:
        raise ValueError("در هر نوبت حداکثر ۱۰۰ کانفیگ بفرستید.")
    invalid = [line for line in lines if not _valid_config(line)]
    if invalid:
        raise ValueError("هر خط باید یک لینک معتبر از نوع VLESS، VMess، Trojan، Shadowsocks، Hysteria2، TUIC یا WireGuard باشد.")
    return lines


async def _notify_admins_of_receipt(
    bot: Bot,
    settings: Settings,
    db: Database,
    secret_box: SecretBox,
    order_id: int,
) -> None:
    order = await db.order_for_admin(order_id)
    if not order or not order.get("receipt_ciphertext"):
        return
    receipt = secret_box.decrypt(str(order["receipt_ciphertext"]))
    username = f"@{order['username']}" if order.get("username") else "ثبت نشده"
    caption = (
        f"رسید سفارش #{order_id}\n"
        f"کاربر: {username} ({order['user_id']})\n"
        f"پلن: {order['plan_name']}\n"
        f"{_admin_amount_summary(order)}"
    )
    for admin_id in settings.ids_for_role("finance"):
        try:
            if order.get("receipt_kind") == "photo":
                await bot.send_photo(
                    admin_id,
                    receipt,
                    caption=(caption + "\nیادداشت: " + receipt_note(order, secret_box))[:1000],
                    reply_markup=_order_actions(order_id),
                )
            else:
                await bot.send_message(
                    admin_id,
                    caption + "\n\nرسید/کد پیگیری:\n" + receipt,
                    reply_markup=_order_actions(order_id),
                )
        except TelegramAPIError:
            # Never log a receipt, a config link, or a bot token.
            log.warning("Could not notify admin %s about order %s", admin_id, order_id)


def receipt_note(order: dict, secret_box: SecretBox) -> str:
    """Photo captions are kept as a second encrypted value only when present."""
    note_ciphertext = order.get("receipt_note_ciphertext")
    if not note_ciphertext:
        return "بدون توضیح"
    return secret_box.decrypt(str(note_ciphertext))[:500]


async def _create_and_show_order(
    message: Message,
    user_id: int,
    plan_id: int,
    coupon_code: str | None,
    settings: Settings,
    db: Database,
    requested_gb: int | None = None,
    expected_volume_rate_toman: int | None = None,
    bale_enabled: bool = False,
) -> str:
    manual_enabled = bool(settings.payment_instructions) and not settings.payment_instructions.startswith("Please configure")
    if not manual_enabled and not bale_enabled:
        await message.answer("پرداخت هنوز توسط مدیر تنظیم نشده است.")
        return "payment_unconfigured"
    status, order = await db.create_order(
        user_id,
        plan_id,
        settings.order_ttl_minutes,
        coupon_code=coupon_code,
        requested_gb=requested_gb,
        expected_volume_rate_toman=expected_volume_rate_toman,
        require_verified_phone=settings.phone_verification_required,
    )
    if status == "plan_unavailable":
        await message.answer("این پلن دیگر فعال نیست.")
        return status
    if status == "out_of_stock":
        await message.answer("موجودی این پلن تمام شده است.")
        return status
    if status == "volume_required":
        await message.answer("برای این سرویس ابتدا حجم را انتخاب کنید.")
        return status
    if status in {"invalid_volume", "volume_not_applicable"}:
        await message.answer("حجم انتخابی معتبر نیست؛ دوباره از منوی خرید انتخاب کنید.")
        return status
    if status == "price_changed":
        await message.answer("تعرفه در زمان انتخاب شما تغییر کرد؛ سرویس را دوباره انتخاب کنید تا قیمت تازه نمایش داده شود.")
        return status
    if status == "phone_required":
        await message.answer("برای ثبت سفارش، ابتدا شمارهٔ متعلق به حساب تلگرام خود را با دکمهٔ «تأیید شماره» ارسال کنید.", reply_markup=main_keyboard())
        return status
    if status == "existing":
        order_id = int(order["id"]) if order else 0
        existing_status = str(order["status"]) if order else ""
        text = (
            f"سفارش #{order_id} شما در انتظار بررسی رسید است."
            if existing_status == "pending_review"
            else f"شما سفارش باز #{order_id} دارید. رسید را بفرستید یا تا پایان مهلت سفارش قبلی صبر کنید."
        )
        await message.answer(text)
        return status
    coupon_errors = {
        "invalid_coupon": "کد تخفیف معتبر یا فعال نیست. کد را بررسی و دوباره بفرستید.",
        "coupon_expired": "اعتبار زمانی این کد تخفیف تمام شده است.",
        "coupon_used": "این کد قبلاً توسط حساب شما استفاده شده است.",
        "coupon_exhausted": "ظرفیت استفاده از این کد تخفیف تمام شده است.",
        "coupon_not_applicable": "مبلغ این پلن برای اعمال تخفیف کافی نیست.",
    }
    if status in coupon_errors:
        await message.answer(coupon_errors[status])
        return status
    if order is None:
        await message.answer("ثبت سفارش انجام نشد؛ دوباره تلاش کنید.")
        return "order_error"

    payment_text = (
        f"سفارش #{order['id']} ثبت شد.\n"
        f"پلن: {order['plan_name']}\n"
    )
    if order.get("requested_gb") is not None:
        payment_text += (
            f"حجم: {int(order['requested_gb'])} GB · نرخ: {_price(int(order['price_per_gb_toman']))} برای هر GB\n"
        )
    discount = int(order.get("discount_toman", 0))
    reseller_discount = int(order.get("reseller_discount_toman", 0))
    if discount or reseller_discount:
        payment_text += (
            f"قیمت اولیه: {_price(int(order['original_amount_toman']))}\n"
        )
        if discount:
            payment_text += f"کد تخفیف {order['coupon_code']}: −{_price(discount)}\n"
        if reseller_discount:
            payment_text += f"تخفیف نماینده: −{_price(reseller_discount)}\n"
    payment_text += f"مبلغ نهایی: {_price(int(order['amount_toman']))}\n"
    if bale_enabled:
        payment_text += "\n\nروش پرداخت را انتخاب کنید."
        payment_rows = [[InlineKeyboardButton(
            text="پرداخت با کیف‌پول بله", callback_data=f"payment:bale:{order['id']}"
        )]]
        if manual_enabled:
            payment_rows.append([InlineKeyboardButton(
                text="کارت‌به‌کارت", callback_data=f"payment:manual:{order['id']}"
            )])
        payment_rows.append([InlineKeyboardButton(text="لغو سفارش", callback_data=f"cancel:{order['id']}")])
        markup = InlineKeyboardMarkup(inline_keyboard=payment_rows)
    else:
        if settings.payment_cardholder:
            payment_text += f"به نام: {settings.payment_cardholder}\n"
        payment_text += (
            f"\nاطلاعات پرداخت:\n{settings.payment_instructions}\n\n"
            f"پس از واریز، عکس رسید یا کد پیگیری را همین‌جا بفرستید. مهلت ثبت رسید {settings.order_ttl_minutes} دقیقه است."
        )
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="لغو سفارش", callback_data=f"cancel:{order['id']}"
        )]])
    await message.answer(payment_text[:3900], reply_markup=markup)
    return "created"


def build_router(deps: Dependencies) -> Router:
    router = Router(name="vpnshop")
    limiter = RateLimitMiddleware(deps.settings)
    private_chats = PrivateChatMiddleware()
    channel_membership = ChannelMembershipMiddleware(deps.settings)
    router.message.middleware(private_chats)
    router.callback_query.middleware(private_chats)
    router.message.middleware(channel_membership)
    router.callback_query.middleware(channel_membership)
    router.message.middleware(limiter)
    router.callback_query.middleware(limiter)

    @router.message(Command("start"))
    async def start(message: Message, settings: Settings, db: Database) -> None:
        if message.from_user is None:
            return
        await db.upsert_user(message.from_user.id, message.from_user.username)
        parts = (message.text or "").split(maxsplit=1)
        referral_code = referral_from_start_payload(parts[1]) if len(parts) == 2 else None
        referral_status = await db.attribute_referral(message.from_user.id, referral_code) if referral_code else None
        welcome = "سلام! از این ربات می‌توانید پلن‌های VPN را ببینید، سفارش ثبت کنید و سرویس‌های خریداری‌شده را دوباره دریافت کنید."
        if referral_status == "attributed":
            welcome += "\nمعرف شما ثبت شد."
        await message.answer(
            welcome,
            reply_markup=main_keyboard(settings.mini_app_url),
        )

    @router.message(F.contact)
    async def verify_phone(message: Message, db: Database, secret_box: SecretBox) -> None:
        user = message.from_user
        contact = message.contact
        if user is None or contact is None:
            return
        if contact.user_id != user.id:
            await message.answer("فقط شمارهٔ متصل به حساب خودتان را از دکمهٔ تأیید شماره ارسال کنید.", reply_markup=main_keyboard())
            return
        raw_phone = _normalize_digits(contact.phone_number or "")
        compact_phone = re.sub(r"[\s().-]", "", raw_phone)
        if not re.fullmatch(r"\+?\d{7,15}", compact_phone):
            await message.answer("شمارهٔ ارسالی قالب معتبر ندارد؛ دوباره از دکمهٔ تأیید شماره بفرستید.", reply_markup=main_keyboard())
            return
        await db.upsert_user(user.id, user.username)
        await db.save_verified_phone(user.id, secret_box.encrypt(compact_phone))
        await message.answer("شماره تأیید شد و به‌صورت رمزگذاری‌شده نگه‌داری می‌شود.", reply_markup=main_keyboard())

    @router.callback_query(F.data == "channel:check")
    async def confirm_channel_membership(callback: CallbackQuery) -> None:
        await callback.answer("عضویت تأیید شد.")

    @router.message(Command("help"))
    @router.message(F.text == BTN_HELP)
    async def help_message(message: Message) -> None:
        await message.answer(
            "برای خرید، «خرید اشتراک» را بزنید. بعد از ثبت سفارش، مبلغ را طبق راهنمای پرداخت واریز کنید و تصویر رسید یا کد پیگیری را همین‌جا بفرستید.\n"
            "پس از تأیید پرداخت توسط مدیر، کانفیگ در همین گفتگو تحویل می‌شود و از «سرویس‌های من» هم قابل دریافت است.\n"
            "برای پشتیبانی از دکمهٔ «پشتیبانی» استفاده کنید؛ پیگیری تیکت‌ها با /mytickets و پاسخ به تیکت باز با /supportreply <شناسه> <پیام> انجام می‌شود.\n"
            "برای درخواست همکاری فروش، /reseller را بزنید. نمایندهٔ فعال برای لینک معرفی /myreferral را بزند؛ درخواست تسویه از صفحهٔ وب نمایندگی انجام می‌شود.",
            reply_markup=main_keyboard(),
        )

    @router.message(Command("admin"))
    async def admin_help(message: Message, settings: Settings) -> None:
        if not message.from_user or not _is_admin(message.from_user.id, settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        await message.answer(
            "پنل مدیریت:\n"
            "/addplan — ساخت پلن\n"
            "/addpanelplan <کلیدپنل> <روز> <گیگابایت> — ساخت پلن پنلی\n"
            "/addvolumeplan <کلیدپنل> <روز> — ساخت سرویس حجمی با نرخ‌های پلکانی\n"
            "/setrates <شناسهٔ پلن> — تغییر نرخ‌های سرویس حجمی\n"
            "کلید پنل‌ها در PANEL_CONFIGS_JSON تنظیم می‌شود.\n"
            "/addcoupon <کد> <درصد> [سقف‌مصرف] [روزاعتبار] — ساخت کد تخفیف\n"
            "/coupons — فهرست کدها و مصرف\n"
            "/disablecoupon <کد> — غیرفعال‌کردن کد\n"
            "/tickets — تیکت‌های باز\n"
            "/ticket <شناسه> — مشاهدهٔ سابقهٔ تیکت\n"
            "/ticketreply <شناسه> <متن> — پاسخ به تیکت\n"
            "/ticketclose <شناسه> — بستن تیکت\n"
            "/staff — نمایش دسترسی‌های حساب عملیاتی\n"
            "/plans — فهرست پلن‌ها و موجودی\n"
            "/addstock <شناسهٔ پلن> — افزودن کانفیگ، هر لینک در یک خط\n"
            "/orders — رسیدهای منتظر بررسی\n"
            "/resellerrequests — درخواست نمایندگی\n"
            "/resellerapprove <کاربر> <درصد>، /resellerreject <کاربر>\n"
            "/resellerdiscount <کاربر> <درصد> [پلن]، /resellercommission <کاربر> <درصد>، /resellerdisable <کاربر>\n"
            "/stats — آمار فروش\n"
            "/reply <شناسهٔ کاربر> <متن> — پاسخ به کاربر\n"
            "/cancel — لغو ویزارد جاری"
        )

    @router.message(Command("staff"))
    async def staff_help(message: Message, settings: Settings) -> None:
        if not message.from_user or not _is_staff(message.from_user.id, settings):
            await message.answer("این فرمان برای حساب‌های عملیاتی است.")
            return
        user_id = message.from_user.id
        lines = ["دسترسی‌های این حساب:"]
        if _is_admin(user_id, settings):
            lines.append("مالک: دسترسی کامل به همهٔ بخش‌ها")
        else:
            if _has_role(user_id, "finance", settings):
                lines.append("مالی: /orders، /stats، /addcoupon، /coupons، /disablecoupon، /resellerrequests، /resellerapprove، /resellerreject، /resellerdiscount، /resellercommission، /resellerdisable")
            if _has_role(user_id, "support", settings):
                lines.append("پشتیبانی: /tickets، /ticket، /ticketreply، /ticketclose، /reply")
            if _has_role(user_id, "technical", settings):
                lines.append("فنی: /plans، /addplan، /addpanelplan، /addvolumeplan، /setrates، /addstock")
        lines.append("برای کار با ربات، ابتدا /start را بزنید تا اعلان‌های عملیاتی به شما برسند.")
        await message.answer("\n".join(lines))

    @router.message(F.text == BTN_SHOP)
    async def show_shop(message: Message, db: Database) -> None:
        plans = await db.list_plans()
        if not plans:
            await message.answer("فعلاً پلنی برای فروش موجود نیست.", reply_markup=main_keyboard())
            return
        rows = []
        for plan in plans:
            stock = int(plan["stock"] or 0)
            if plan["provider_key"] == "inventory" and stock <= 0:
                continue
            if plan["pricing_mode"] == "per_gb":
                tiers = plan.get("pricing_tiers") or []
                if not tiers:
                    continue
                service_info = f"از {_price(int(tiers[0]['rate_toman']))}/GB · {plan['duration_days']} روز"
                label = f"{plan['name']} · {service_info}"
            else:
                service_info = (
                    f"{plan['duration_days']}روز/{plan['data_limit_gb']}GB"
                    if plan["provider_key"] != "inventory"
                    else f"موجودی {stock}"
                )
                label = f"{plan['name']} · {_price(int(plan['price_toman']))} · {service_info}"
            rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"plan:{plan['id']}")])
        if not rows:
            await message.answer("موجودی همهٔ پلن‌ها تمام شده است.", reply_markup=main_keyboard())
            return
        await message.answer("پلن موردنظر را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("plan:"))
    async def show_plan(callback: CallbackQuery, db: Database) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        try:
            plan_id = int((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("پلن نامعتبر است.", show_alert=True)
            return
        plans = await db.list_plans()
        plan = next((item for item in plans if int(item["id"]) == plan_id), None)
        if not plan:
            await callback.answer("این پلن دیگر در دسترس نیست.", show_alert=True)
            return
        description = str(plan["description"] or "").strip()
        stock = int(plan["stock"] or 0)
        if plan["pricing_mode"] == "per_gb":
            tiers = plan.get("pricing_tiers") or []
            rate_lines = []
            for index, tier in enumerate(tiers):
                min_gb = int(tier["min_gb"])
                rate = _price(int(tier["rate_toman"]))
                if index + 1 < len(tiers):
                    max_gb = int(tiers[index + 1]["min_gb"]) - 1
                    interval = f"{min_gb} تا {max_gb} GB"
                else:
                    interval = f"از {min_gb} GB به بالا"
                rate_lines.append(f"{interval}: {rate} برای هر GB")
            service_info = f"مدت: {plan['duration_days']} روز\nنرخ‌ها:\n" + "\n".join(rate_lines)
            price_text = "قیمت نهایی بر اساس حجم انتخابی محاسبه می‌شود."
            callback_data = f"buyvolume:{plan_id}"
        elif plan["provider_key"] == "inventory":
            service_info = f"موجودی: {stock}"
            price_text = f"قیمت: {_price(int(plan['price_toman']))}"
            callback_data = f"buy:{plan_id}"
        else:
            service_info = f"مدت: {plan['duration_days']} روز\nحجم: {plan['data_limit_gb']} گیگابایت"
            price_text = f"قیمت: {_price(int(plan['price_toman']))}"
            callback_data = f"buy:{plan_id}"
        text = f"{plan['name']}\n{price_text}\n{service_info}"
        if description:
            text += f"\n\n{description}"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🛍 ثبت سفارش", callback_data=callback_data)
        ]])
        if callback.message:
            await callback.message.answer(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data.startswith("buyvolume:"))
    async def begin_volume_checkout(
        callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        if not await _has_checkout_phone(callback, settings, db):
            return
        if (not settings.payment_instructions or settings.payment_instructions.startswith("Please configure")) and deps.bale_client is None:
            await callback.answer("پرداخت هنوز توسط مدیر تنظیم نشده است.", show_alert=True)
            return
        try:
            plan_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("پلن نامعتبر است.", show_alert=True)
            return
        plan = next((p for p in await db.list_plans() if int(p["id"]) == plan_id), None)
        if not plan or plan["pricing_mode"] != "per_gb" or not plan.get("pricing_tiers"):
            await callback.answer("تعرفهٔ حجمی این سرویس در دسترس نیست.", show_alert=True)
            return
        await state.clear()
        await state.update_data(plan_id=plan_id)
        await state.set_state(VolumeCheckout.gb)
        if isinstance(callback.message, Message):
            await callback.message.answer(
                f"حجم موردنیاز را به GB و به‌صورت عدد صحیح بفرستید (۱ تا {MAX_VOLUME_GB:,}).\n"
                "نرخ هر گیگ بر اساس سطح تعرفه و برای کل حجم انتخابی محاسبه می‌شود. برای لغو /cancel را بزنید."
            )
        await callback.answer()

    @router.message(Command("baleconnect"))
    async def create_bale_connection_code(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user:
            return
        if deps.bale_client is None:
            await message.answer("پرداخت بله هنوز توسط مدیر تنظیم نشده است.")
            return
        await db.upsert_user(message.from_user.id, message.from_user.username)
        code = secrets.token_urlsafe(24)
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        status = await db.create_bale_link_code(message.from_user.id, code_hash)
        if status == "already_linked":
            await message.answer("حساب بلهٔ شما قبلاً متصل شده است.")
            return
        if status != "created":
            await message.answer("ساخت کد اتصال انجام نشد؛ دوباره تلاش کنید.")
            return
        bale_name = f"@{settings.bale_bot_username}" if settings.bale_bot_username else "ربات بلهٔ فروشگاه"
        await message.answer(
            f"کد اتصال یک‌بارمصرف شما برای ۱۰ دقیقه معتبر است. در {bale_name} این دستور را بفرستید:\n"
            f"/start {code}\n\nاین کد را فقط در بازوی بلهٔ همین فروشگاه وارد کنید."
        )

    @router.message(Command("reseller"))
    async def apply_for_reseller(message: Message, settings: Settings, db: Database, bot: Bot) -> None:
        if not message.from_user:
            return
        await db.upsert_user(message.from_user.id, message.from_user.username)
        status = await db.request_reseller(message.from_user.id)
        messages = {
            "submitted": "درخواست نمایندگی ثبت شد و برای بررسی به واحد مالی فرستاده شد.",
            "already_pending": "درخواست نمایندگی شما هنوز در صف بررسی است.",
            "already_active": "حساب شما از قبل نمایندهٔ فعال است.",
            "user_not_found": "حساب کاربری پیدا نشد؛ ابتدا /start را بزنید.",
        }
        await message.answer(messages.get(status, "ثبت درخواست انجام نشد."))
        if status == "submitted":
            for admin_id in settings.ids_for_role("finance"):
                try:
                    await bot.send_message(
                        admin_id,
                        f"درخواست نمایندگی تازه از حساب تلگرام {message.from_user.id}. برای بررسی، /resellerrequests را بزنید.",
                    )
                except TelegramAPIError:
                    log.warning("Could not notify finance about reseller application %s", message.from_user.id)

    @router.message(Command("myreferral"))
    async def my_referral(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user:
            return
        status = await db.reseller_status(message.from_user.id)
        if not status.get("active") or not status.get("referral_code"):
            await message.answer("این فرمان برای نمایندهٔ فعال در دسترس است. برای درخواست همکاری /reseller را بزنید.")
            return
        code = str(status["referral_code"])
        lines = [
            f"کد معرفی شما: {code}",
            f"پورسانت سفارش‌های تحویل‌شده: {int(status.get('commission_percent') or 0)}٪",
            f"قابل تسویه: {_price(int(status.get('available_commission_toman') or 0))}",
            f"در صف تسویه: {_price(int(status.get('reserved_commission_toman') or 0))}",
            f"تسویه‌شده: {_price(int(status.get('paid_commission_toman') or 0))}",
        ]
        if settings.telegram_bot_username:
            lines.append(f"لینک معرفی تلگرام: https://t.me/{settings.telegram_bot_username}?start=ref_{code}")
        lines.append("درخواست تسویهٔ بانکی را از صفحهٔ وب بخش نمایندگی ثبت کنید.")
        await message.answer("\n".join(lines))

    @router.callback_query(F.data.startswith("payment:bale:"))
    async def start_bale_payment(callback: CallbackQuery, settings: Settings, db: Database) -> None:
        if deps.bale_client is None or callback.from_user is None:
            await callback.answer("پرداخت بله در دسترس نیست.", show_alert=True)
            return
        try:
            order_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        bale_user_id = await db.bale_user_for_telegram_user(callback.from_user.id)
        if bale_user_id is None:
            await callback.answer("ابتدا حساب بله را متصل کنید.", show_alert=True)
            if isinstance(callback.message, Message):
                await callback.message.answer("برای اتصال، /baleconnect را بزنید و کد را در بازوی بلهٔ فروشگاه وارد کنید.")
            return
        payload = secrets.token_urlsafe(24)
        payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        status, intent = await db.create_bale_payment_intent(
            order_id, callback.from_user.id, payload, payload_hash
        )
        if status != "created" or intent is None:
            texts = {
                "not_found": "سفارش متعلق به شما پیدا نشد.",
                "not_waiting": "این سفارش دیگر منتظر پرداخت نیست.",
                "expired": "مهلت پرداخت سفارش تمام شده است.",
                "bale_unlinked": "ابتدا حساب بله را متصل کنید.",
                "amount_too_large": "مبلغ از سقف پشتیبانی کیف‌پول بله بیشتر است؛ کارت‌به‌کارت را انتخاب کنید.",
                "intent_conflict": "صورتحساب قبلی هنوز در حال ثبت است؛ چند لحظه بعد دوباره تلاش کنید.",
            }
            await callback.answer(texts.get(status, "ساخت صورتحساب انجام نشد."), show_alert=True)
            return
        await callback.answer("در حال ارسال صورتحساب بله…")
        try:
            await deps.bale_client.send_invoice(
                chat_id=int(intent["bale_user_id"]),
                title=str(intent["plan_name"]),
                description=f"سفارش VPN شماره {order_id}",
                payload=str(intent["payload"]),
                amount_irr=int(intent["amount_irr"]),
            )
        except (BaleApiError, ValueError):
            log.warning("Could not send Bale invoice for order %s", order_id)
            if isinstance(callback.message, Message):
                await callback.message.answer("ارسال صورتحساب بله انجام نشد. دوباره تلاش کنید یا روش کارت‌به‌کارت را انتخاب کنید.")
            return
        if isinstance(callback.message, Message):
            await callback.message.answer("صورتحساب در گفتگوی بازوی بله برای شما ارسال شد. پس از پرداخت، رسید به‌صورت خودکار بررسی می‌شود.")

    @router.callback_query(F.data.startswith("payment:manual:"))
    async def choose_manual_payment(callback: CallbackQuery, settings: Settings, db: Database) -> None:
        if callback.from_user is None:
            await callback.answer()
            return
        if not settings.payment_instructions or settings.payment_instructions.startswith("Please configure"):
            await callback.answer("پرداخت کارت‌به‌کارت توسط مدیر تنظیم نشده است.", show_alert=True)
            return
        try:
            order_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        if not await db.choose_manual_payment(order_id, callback.from_user.id):
            await callback.answer("این سفارش دیگر قابل تغییر روش پرداخت نیست.", show_alert=True)
            return
        await callback.answer("روش کارت‌به‌کارت انتخاب شد.")
        if isinstance(callback.message, Message):
            text = f"اطلاعات پرداخت سفارش #{order_id}:\n{settings.payment_instructions}"
            if settings.payment_cardholder:
                text += f"\nبه نام: {settings.payment_cardholder}"
            text += f"\n\nعکس رسید یا کد پیگیری را همین‌جا بفرستید. مهلت {settings.order_ttl_minutes} دقیقه است."
            await callback.message.answer(text[:3900])

    @router.message(VolumeCheckout.gb, Command("cancel"))
    async def cancel_volume_checkout(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("انتخاب حجم لغو شد.")

    @router.message(VolumeCheckout.gb, F.text)
    async def submit_volume(
        message: Message, state: FSMContext, db: Database,
    ) -> None:
        raw = _normalize_digits(message.text or "")
        if not re.fullmatch(r"\d{1,7}", raw):
            await message.answer(f"حجم را به عدد صحیح بین ۱ تا {MAX_VOLUME_GB:,} GB وارد کنید.")
            return
        volume_gb = int(raw)
        if not 1 <= volume_gb <= MAX_VOLUME_GB:
            await message.answer(f"حجم باید بین ۱ تا {MAX_VOLUME_GB:,} GB باشد.")
            return
        data = await state.get_data()
        try:
            plan_id = int(data["plan_id"])
        except (KeyError, TypeError, ValueError):
            await state.clear()
            await message.answer("وضعیت خرید پیدا نشد؛ دوباره سرویس را انتخاب کنید.")
            return
        plan = next((p for p in await db.list_plans() if int(p["id"]) == plan_id), None)
        if not plan or plan["pricing_mode"] != "per_gb":
            await state.clear()
            await message.answer("سرویس حجمی دیگر در دسترس نیست؛ دوباره انتخاب کنید.")
            return
        try:
            rate, subtotal = calculate_volume_price(
                volume_gb,
                [(int(tier["min_gb"]), int(tier["rate_toman"])) for tier in plan["pricing_tiers"]],
            )
        except ValueError:
            await state.clear()
            await message.answer("تعرفهٔ این سرویس کامل نیست؛ با پشتیبانی تماس بگیرید.")
            return
        await state.update_data(
            plan_id=plan_id,
            requested_gb=volume_gb,
            expected_volume_rate_toman=rate,
        )
        await state.set_state(CouponCheckout.choice)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎟 وارد کردن کد تخفیف", callback_data=f"coupon:apply:{plan_id}")],
            [InlineKeyboardButton(text="ادامه بدون کد", callback_data=f"coupon:skip:{plan_id}")],
        ])
        await message.answer(
            f"سرویس: {plan['name']}\nحجم: {volume_gb} GB\n"
            f"نرخ انتخاب‌شده: {_price(rate)}/GB\nجمع قبل از تخفیف: {_price(subtotal)}\n\n"
            "اگر کد تخفیف دارید وارد کنید؛ در غیر این صورت ادامه دهید.",
            reply_markup=keyboard,
        )

    @router.callback_query(F.data.startswith("buy:"))
    async def buy_plan(
        callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        if not await _has_checkout_phone(callback, settings, db):
            return
        if (not settings.payment_instructions or settings.payment_instructions.startswith("Please configure")) and deps.bale_client is None:
            await callback.answer("پرداخت هنوز توسط مدیر تنظیم نشده است.", show_alert=True)
            return
        try:
            plan_id = int((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("پلن نامعتبر است.", show_alert=True)
            return
        plan = next((p for p in await db.list_plans() if int(p["id"]) == plan_id), None)
        if not plan or plan["pricing_mode"] != "fixed":
            await callback.answer("این سرویس باید از مسیر انتخاب حجم خریداری شود.", show_alert=True)
            return
        await state.clear()
        await state.update_data(plan_id=plan_id, requested_gb=None)
        await state.set_state(CouponCheckout.choice)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎟 وارد کردن کد تخفیف", callback_data=f"coupon:apply:{plan_id}")],
            [InlineKeyboardButton(text="ادامه بدون کد", callback_data=f"coupon:skip:{plan_id}")],
        ])
        if isinstance(callback.message, Message):
            await callback.message.answer("اگر کد تخفیف دارید وارد کنید؛ در غیر این صورت ادامه دهید.", reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data.startswith("coupon:apply:"))
    async def begin_coupon_checkout(callback: CallbackQuery, state: FSMContext) -> None:
        try:
            plan_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("پلن نامعتبر است.", show_alert=True)
            return
        data = await state.get_data()
        if data.get("plan_id") != plan_id:
            await callback.answer("این انتخاب خرید منقضی شده است؛ دوباره سرویس را انتخاب کنید.", show_alert=True)
            return
        await state.set_state(CouponCheckout.code)
        if isinstance(callback.message, Message):
            await callback.message.answer("کد تخفیف را بفرستید. برای انصراف /cancel را بزنید.")
        await callback.answer()

    @router.callback_query(F.data.startswith("coupon:skip:"))
    async def skip_coupon_checkout(
        callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database
    ) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        try:
            plan_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("پلن نامعتبر است.", show_alert=True)
            return
        data = await state.get_data()
        if data.get("plan_id") != plan_id:
            await callback.answer("این انتخاب خرید منقضی شده است؛ دوباره سرویس را انتخاب کنید.", show_alert=True)
            return
        requested_gb = data.get("requested_gb")
        expected_rate = data.get("expected_volume_rate_toman")
        await state.clear()
        await callback.answer("در حال ثبت سفارش…")
        if isinstance(callback.message, Message):
            await _create_and_show_order(
                callback.message, callback.from_user.id, plan_id, None, settings, db,
                requested_gb=int(requested_gb) if requested_gb is not None else None,
                expected_volume_rate_toman=int(expected_rate) if expected_rate is not None else None,
                bale_enabled=deps.bale_client is not None,
            )

    @router.message(CouponCheckout.choice, Command("cancel"))
    @router.message(CouponCheckout.code, Command("cancel"))
    async def cancel_coupon_checkout(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("ورود کد تخفیف لغو شد. برای ادامه، دوباره پلن را انتخاب کنید.")

    @router.message(CouponCheckout.code, F.text)
    async def submit_coupon_code(
        message: Message, state: FSMContext, settings: Settings, db: Database
    ) -> None:
        if not message.from_user:
            await state.clear()
            return
        code = (message.text or "").strip()
        if not code:
            await message.answer("کد تخفیف خالی است؛ کد را بفرستید یا /cancel را بزنید.")
            return
        data = await state.get_data()
        try:
            plan_id = int(data["plan_id"])
        except (KeyError, TypeError, ValueError):
            await state.clear()
            await message.answer("وضعیت خرید پیدا نشد؛ دوباره پلن را انتخاب کنید.")
            return
        status = await _create_and_show_order(
            message, message.from_user.id, plan_id, code, settings, db,
            requested_gb=int(data["requested_gb"]) if data.get("requested_gb") is not None else None,
            expected_volume_rate_toman=(
                int(data["expected_volume_rate_toman"])
                if data.get("expected_volume_rate_toman") is not None else None
            ),
            bale_enabled=deps.bale_client is not None,
        )
        if status not in {
            "invalid_coupon", "coupon_expired", "coupon_used", "coupon_exhausted", "coupon_not_applicable"
        }:
            await state.clear()

    @router.callback_query(F.data.startswith("cancel:"))
    async def cancel_order(callback: CallbackQuery, db: Database) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        try:
            order_id = int((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        cancelled = await db.cancel_order(order_id, callback.from_user.id)
        if callback.message:
            await callback.message.answer("سفارش لغو شد و موجودی آزاد شد." if cancelled else "این سفارش قابل لغو نیست.")
        await callback.answer()

    @router.message(F.text == BTN_SERVICES)
    async def show_services(message: Message, db: Database) -> None:
        if not message.from_user:
            return
        services = await db.my_services(message.from_user.id)
        if not services:
            await message.answer("هنوز خرید تأییدشده‌ای ندارید.", reply_markup=main_keyboard())
            return
        rows = [
            [InlineKeyboardButton(
                text=f"#{item['order_id']} · {item['plan_name']}",
                callback_data=f"service:{item['order_id']}",
            )]
            for item in services
        ]
        await message.answer("برای دریافت دوبارهٔ کانفیگ، سفارش را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("service:"))
    async def resend_service(callback: CallbackQuery, db: Database, secret_box: SecretBox) -> None:
        if not callback.from_user:
            await callback.answer()
            return
        try:
            order_id = int((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("سفارش نامعتبر است.", show_alert=True)
            return
        services = await db.my_services(callback.from_user.id)
        service = next((item for item in services if int(item["order_id"]) == order_id), None)
        if not service:
            await callback.answer("این سرویس متعلق به حساب شما نیست.", show_alert=True)
            return
        config = secret_box.decrypt(str(service["ciphertext"]))
        if callback.message:
            await callback.message.answer(f"سرویس سفارش #{order_id} · {service['plan_name']}\n\n{config}")
        await callback.answer("کانفیگ ارسال شد.")

    @router.message(F.text == BTN_SUPPORT)
    async def support(message: Message, state: FSMContext, settings: Settings) -> None:
        await state.clear()
        await state.set_state(SupportWizard.message)
        prompt = (
            "پیام خود را در یک متن تا ۳۰۰۰ نویسه بفرستید. اگر تیکت بازی دارید، پیام به همان افزوده می‌شود؛ "
            "در غیر این صورت تیکت تازه می‌سازیم. مدیران از همین ربات پاسخ می‌دهند.\n"
            "برای انصراف /cancel را بزنید."
        )
        if settings.support_username:
            prompt += f"\nراه ارتباط جایگزین: @{settings.support_username}"
        await message.answer(prompt)

    @router.message(SupportWizard.message, Command("cancel"))
    async def cancel_support_message(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("ارسال پیام پشتیبانی لغو شد.")

    @router.message(SupportWizard.message, F.text & ~F.text.startswith("/"))
    async def submit_support_message(
        message: Message, state: FSMContext, settings: Settings, db: Database,
        secret_box: SecretBox, bot: Bot,
    ) -> None:
        if not message.from_user:
            await state.clear()
            return
        body = (message.text or "").strip()
        if not body or len(body) > 3000 or body.startswith("/"):
            await message.answer("پیام باید بین ۱ تا ۳۰۰۰ نویسه باشد؛ برای انصراف /cancel را بزنید.")
            return
        await db.upsert_user(message.from_user.id, message.from_user.username)
        ticket_id, created = await db.open_or_reply_ticket(
            message.from_user.id, secret_box.encrypt(body)
        )
        await state.clear()
        await message.answer(
            f"پیام شما در {'تیکت تازه' if created else 'تیکت باز'} #{ticket_id} ثبت شد. برای پیگیری سابقه /mytickets را بزنید؛ "
            f"برای پیام بعدی به همین تیکت باز از /supportreply {ticket_id} <پیام> استفاده کنید."
        )
        await _notify_support_admins(bot, settings, ticket_id, message.from_user.id, body)

    @router.message(Command("mytickets"))
    async def my_tickets(message: Message, db: Database, secret_box: SecretBox) -> None:
        if not message.from_user:
            return
        tickets = await db.my_support_tickets(message.from_user.id)
        if not tickets:
            await message.answer("هنوز تیکت پشتیبانی ندارید. از دکمهٔ «پشتیبانی» برای ثبت پیام استفاده کنید.")
            return
        for ticket in tickets:
            status = "باز" if ticket["status"] == "open" else "بسته"
            try:
                last_body = secret_box.decrypt(str(ticket["last_body_ciphertext"]))
            except ValueError:
                log.error("Could not decrypt support ticket %s for user %s", ticket["id"], message.from_user.id)
                last_body = "متن پیام در دسترس نیست؛ کلید رمزگذاری ذخیره‌شده را بررسی کنید."
            await message.answer(
                f"تیکت #{ticket['id']} · {status} · آخرین به‌روزرسانی: {ticket['updated_at']}\n"
                f"آخرین پیام: {last_body[:1200]}\n"
                f"سابقه: /ticket {ticket['id']}"
            )

    @router.message(Command("supportreply"))
    async def customer_ticket_reply(
        message: Message, settings: Settings, db: Database, secret_box: SecretBox, bot: Bot,
    ) -> None:
        if not message.from_user:
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3:
            await message.answer("فرمت: /supportreply <شناسهٔ تیکت> <متن پیام>")
            return
        try:
            ticket_id = int(_normalize_digits(parts[1]))
        except ValueError:
            await message.answer("شناسهٔ تیکت باید عددی باشد.")
            return
        body = parts[2].strip()
        if not body or len(body) > 3000:
            await message.answer("متن پیام باید بین ۱ تا ۳۰۰۰ نویسه باشد.")
            return
        if not await db.reply_to_ticket(ticket_id, message.from_user.id, secret_box.encrypt(body)):
            await message.answer("تیکت باز متعلق به شما پیدا نشد. وضعیت را با /mytickets ببینید.")
            return
        await message.answer(f"پیام شما به تیکت #{ticket_id} اضافه شد.")
        await _notify_support_admins(bot, settings, ticket_id, message.from_user.id, body)

    @router.message(Command("ticket"))
    async def show_ticket_history(
        message: Message, settings: Settings, db: Database, secret_box: SecretBox,
    ) -> None:
        if not message.from_user:
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("فرمت: /ticket <شناسهٔ تیکت>")
            return
        try:
            ticket_id = int(_normalize_digits(parts[1]))
        except ValueError:
            await message.answer("شناسهٔ تیکت باید عددی باشد.")
            return
        can_view_all = _has_role(message.from_user.id, "support", settings)
        records = await db.support_ticket_messages(
            ticket_id, user_id=None if can_view_all else message.from_user.id, limit=20
        )
        if records is None:
            await message.answer("تیکت پیدا نشد یا دسترسی مشاهدهٔ آن را ندارید.")
            return
        if not records:
            await message.answer("این تیکت هنوز پیامی ندارد.")
            return
        chunks: list[str] = []
        current = f"سابقهٔ تیکت #{ticket_id} (۲۰ پیام آخر حداکثر):\n\n"
        for record in records:
            try:
                body = secret_box.decrypt(str(record["body_ciphertext"]))
            except ValueError:
                log.error("Could not decrypt support ticket %s history", ticket_id)
                body = "[متن پیام قابل رمزگشایی نیست]"
            sender = "پشتیبانی" if _is_staff(int(record["sender_id"]), settings) else "مشتری"
            item = f"{sender} · {record['created_at']}\n{body[:1500]}\n\n"
            if len(current) + len(item) > 3500:
                chunks.append(current)
                current = ""
            current += item
        if current:
            chunks.append(current)
        for chunk in chunks:
            await message.answer(chunk)

    @router.message(SupportWizard.message, ~F.text.startswith("/"))
    async def unsupported_support_message(message: Message) -> None:
        await message.answer("لطفاً پیام پشتیبانی را به‌صورت متن بفرستید؛ برای انصراف /cancel را بزنید.")

    @router.message(Command("addvolumeplan"))
    async def begin_add_volume_plan(
        message: Message, state: FSMContext, settings: Settings,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 3:
            available = ", ".join(sorted(settings.panel_configs)) or "هیچ‌کدام تنظیم نشده"
            await message.answer(
                "فرمت: /addvolumeplan <کلیدپنل> <مدت‌روز>\n"
                f"پنل‌های تنظیم‌شده: {available}"
            )
            return
        panel_key = parts[1]
        try:
            duration_days = int(_normalize_digits(parts[2]))
        except ValueError:
            await message.answer("مدت باید عدد صحیح باشد.")
            return
        if panel_key not in settings.panel_configs:
            await message.answer("این کلید پنل در PANEL_CONFIGS_JSON تنظیم نشده است.")
            return
        if not 1 <= duration_days <= 36500:
            await message.answer("مدت باید بین ۱ تا ۳۶۵۰۰ روز باشد.")
            return
        await state.clear()
        await state.update_data(provider_key=panel_key, duration_days=duration_days)
        await state.set_state(VolumePlanWizard.name)
        await message.answer("نام محصول حجمی را بفرستید (حداکثر ۶۰ نویسه). برای لغو /cancel را بزنید.")

    @router.message(VolumePlanWizard.name)
    async def volume_plan_name(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        name = (message.text or "").strip()
        if not name or len(name) > 60 or name.startswith("/"):
            await message.answer("نام معتبر بین ۱ تا ۶۰ نویسه بفرستید.")
            return
        await state.update_data(plan_name=name)
        await state.set_state(VolumePlanWizard.description)
        await message.answer("توضیح محصول را بفرستید (حداکثر ۳۵۰ نویسه) یا برای خالی‌گذاشتن یک خط تیره بفرستید.")

    @router.message(VolumePlanWizard.description)
    async def volume_plan_description(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        description = (message.text or "").strip()
        if description == "-":
            description = ""
        if len(description) > 350 or description.startswith("/"):
            await message.answer("توضیح باید حداکثر ۳۵۰ نویسه باشد.")
            return
        await state.update_data(plan_description=description)
        await state.set_state(VolumePlanWizard.tiers)
        await message.answer(
            "نرخ‌ها را هرکدام در یک خط با قالب «حداقل GB نرخ‌تومان» بفرستید.\n"
            "نمونه:\n1 7000\n51 6000\n"
            "نرخ سطح انتخاب‌شده برای کل حجم سفارش اعمال می‌شود؛ سطح اول باید از ۱ GB شروع شود."
        )

    @router.message(VolumePlanWizard.tiers)
    async def volume_plan_tiers(
        message: Message, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        text = message.text or ""
        if len(text) > 2000:
            await message.answer("فهرست نرخ‌ها بیش از حد طولانی است؛ حداکثر ۵۰ ردیف بفرستید.")
            return
        try:
            tiers = parse_tier_lines(text)
            data = await state.get_data()
            plan_id = await db.add_volume_plan(
                str(data["plan_name"]),
                str(data.get("plan_description", "")),
                message.from_user.id,
                provider_key=str(data["provider_key"]),
                duration_days=int(data["duration_days"]),
                tiers=tiers,
            )
        except ValueError as exc:
            reasons = {
                "tier_count": "باید بین ۱ تا ۵۰ نرخ وارد کنید.",
                "tier_volume": "حداقل حجم هر سطح باید بین ۱ تا ۱٬۰۰۰٬۰۰۰ GB باشد.",
                "tier_rate": "نرخ هر GB باید عددی مثبت و حداکثر ۱٬۰۰۰٬۰۰۰٬۰۰۰ تومان باشد.",
                "tier_duplicate": "حداقل حجم سطح‌ها نباید تکراری باشد.",
                "tier_first_must_be_one": "اولین سطح باید از ۱ GB شروع شود.",
                "tier_format": "هر خط باید دقیقاً دو عدد داشته باشد: حداقل GB و نرخ تومان.",
                "invalid_volume_plan": "اطلاعات محصول حجمی معتبر نیست.",
            }
            await message.answer(reasons.get(str(exc), "ساخت تعرفه انجام نشد؛ قالب دو عدد در هر خط را بررسی کنید."))
            return
        await state.clear()
        await message.answer(f"محصول حجمی #{plan_id} ساخته شد. با /plans آن را ببینید و فعال‌بودنش را بررسی کنید.")

    @router.message(Command("setrates"))
    async def begin_set_volume_rates(
        message: Message, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not _normalize_digits(parts[1]).isdigit():
            await message.answer("فرمت: /setrates <شناسهٔ پلن حجمی>")
            return
        plan_id = int(_normalize_digits(parts[1]))
        plan = next((p for p in await db.list_plans(include_inactive=True) if int(p["id"]) == plan_id), None)
        if not plan or plan["pricing_mode"] != "per_gb":
            await message.answer("پلن حجمی پیدا نشد.")
            return
        await state.clear()
        await state.update_data(plan_id=plan_id)
        await state.set_state(VolumeRateWizard.lines)
        await message.answer(
            f"نرخ‌های پلن «{plan['name']}» را هرکدام در یک خط بفرستید؛ قالب: حداقل GB نرخ‌تومان.\n"
            "نمونه:\n1 7000\n51 6000\nبرای لغو /cancel را بزنید."
        )

    @router.message(VolumeRateWizard.lines)
    async def set_volume_rates(
        message: Message, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        if len(message.text or "") > 2000:
            await message.answer("فهرست نرخ‌ها بیش از حد طولانی است؛ حداکثر ۵۰ ردیف بفرستید.")
            return
        try:
            tiers = parse_tier_lines(message.text or "")
            data = await state.get_data()
            plan_id = int(data["plan_id"])
            await db.set_volume_plan_tiers(plan_id, tiers, message.from_user.id)
        except ValueError as exc:
            reasons = {
                "tier_count": "باید بین ۱ تا ۵۰ نرخ وارد کنید.",
                "tier_volume": "حداقل حجم هر سطح باید بین ۱ تا ۱٬۰۰۰٬۰۰۰ GB باشد.",
                "tier_rate": "نرخ هر GB باید عددی مثبت و حداکثر ۱٬۰۰۰٬۰۰۰٬۰۰۰ تومان باشد.",
                "tier_duplicate": "حداقل حجم سطح‌ها نباید تکراری باشد.",
                "tier_first_must_be_one": "اولین سطح باید از ۱ GB شروع شود.",
                "tier_format": "هر خط باید دقیقاً دو عدد داشته باشد: حداقل GB و نرخ تومان.",
                "not_volume_plan": "این شناسه مربوط به محصول حجمی نیست.",
            }
            await message.answer(reasons.get(str(exc), "تغییر نرخ انجام نشد؛ ورودی را بررسی کنید."))
            return
        except (KeyError, TypeError):
            await state.clear()
            await message.answer("وضعیت ویزارد از دست رفته است؛ دوباره /setrates را اجرا کنید.")
            return
        await state.clear()
        await message.answer(f"نرخ‌های پلن حجمی #{plan_id} به‌روزرسانی شد.")

    @router.message(Command("addplan"))
    async def begin_add_plan(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        await state.clear()
        await state.update_data(provider_key="inventory", duration_days=30, data_limit_gb=0)
        await state.set_state(PlanWizard.name)
        await message.answer("نام پلن را بفرستید (حداکثر ۶۰ نویسه). برای لغو /cancel را بزنید.")

    @router.message(Command("addpanelplan"))
    async def begin_add_panel_plan(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 4:
            available = ", ".join(sorted(settings.panel_configs)) or "هیچ‌کدام تنظیم نشده"
            await message.answer(
                "فرمت: /addpanelplan <کلیدپنل> <روز> <گیگابایت>\n"
                f"پنل‌های تنظیم‌شده: {available}"
            )
            return
        panel_key = parts[1]
        try:
            duration_days = int(_normalize_digits(parts[2]))
            data_limit_gb = int(_normalize_digits(parts[3]))
        except ValueError:
            await message.answer("روز و حجم باید عدد صحیح باشند.")
            return
        if panel_key not in settings.panel_configs:
            await message.answer("این کلید پنل در PANEL_CONFIGS_JSON تنظیم نشده است.")
            return
        if not 1 <= duration_days <= 36500 or not 1 <= data_limit_gb <= 1_000_000:
            await message.answer("مدت باید بین ۱ تا ۳۶۵۰۰ روز و حجم بین ۱ تا ۱۰۰۰۰۰۰ گیگابایت باشد.")
            return
        await state.clear()
        await state.update_data(
            provider_key=panel_key,
            duration_days=duration_days,
            data_limit_gb=data_limit_gb,
        )
        await state.set_state(PlanWizard.name)
        await message.answer("نام محصول پنلی را بفرستید (حداکثر ۶۰ نویسه). برای لغو /cancel را بزنید.")

    @router.message(Command("addstock"))
    async def begin_add_stock(message: Message, state: FSMContext, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 2 and parts[1].isdigit():
            plan_id = int(parts[1])
            plan = next((p for p in await db.list_plans(include_inactive=True) if int(p["id"]) == plan_id), None)
            if not plan:
                await message.answer("پلن پیدا نشد. با /plans شناسه‌ها را ببینید.")
                return
            if plan["provider_key"] != "inventory":
                await message.answer("این محصول مستقیم از پنل ساخته می‌شود و انبار کانفیگ ندارد.")
                return
            await state.clear()
            await state.update_data(plan_id=plan_id)
            await state.set_state(StockWizard.lines)
            await message.answer(f"کانفیگ‌های پلن «{plan['name']}» را بفرستید؛ هر لینک در یک خط، حداکثر ۱۰۰ خط.")
            return
        plans = [p for p in await db.list_plans(include_inactive=True) if p["provider_key"] == "inventory"]
        if not plans:
            await message.answer("اول با /addplan یک پلن بسازید.")
            return
        rows = [[InlineKeyboardButton(text=f"#{p['id']} · {p['name']}", callback_data=f"stock:{p['id']}")] for p in plans]
        await message.answer("پلنی را برای افزودن موجودی انتخاب کنید:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("stock:"))
    async def choose_stock_plan(callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database) -> None:
        if not _has_role(callback.from_user.id, "technical", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            plan_id = int((callback.data or "").split(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه نامعتبر است.", show_alert=True)
            return
        plan = next((p for p in await db.list_plans(include_inactive=True) if int(p["id"]) == plan_id), None)
        if not plan:
            await callback.answer("پلن پیدا نشد.", show_alert=True)
            return
        if plan["provider_key"] != "inventory":
            await callback.answer("این محصول از پنل ساخته می‌شود و موجودی دستی ندارد.", show_alert=True)
            return
        await state.clear()
        await state.update_data(plan_id=plan_id)
        await state.set_state(StockWizard.lines)
        if callback.message:
            await callback.message.answer(f"کانفیگ‌های پلن «{plan['name']}» را بفرستید؛ هر لینک در یک خط.")
        await callback.answer()

    @router.message(Command("plans"))
    async def admin_plans(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        plans = await db.list_plans(include_inactive=True)
        if not plans:
            await message.answer("پلنی ثبت نشده است. برای شروع /addplan را بزنید.")
            return
        for plan in plans:
            active = bool(plan["active"])
            status = "فعال" if active else "غیرفعال"
            if plan["pricing_mode"] == "per_gb":
                tiers = plan.get("pricing_tiers") or []
                rates = " · ".join(
                    f"از {int(tier['min_gb'])}GB: {_price(int(tier['rate_toman']))}/GB"
                    for tier in tiers
                ) or "تعرفه ثبت نشده"
                details = f"پنل: {plan['provider_key']} · {plan['duration_days']} روز\nنرخ‌ها: {rates} · {status}"
            elif plan["provider_key"] == "inventory":
                details = f"قیمت: {_price(int(plan['price_toman']))}\nموجودی: {int(plan['stock'] or 0)} · {status}"
            else:
                details = (
                    f"قیمت: {_price(int(plan['price_toman']))}\n"
                    f"پنل: {plan['provider_key']} · {plan['duration_days']} روز · {plan['data_limit_gb']} GB · {status}"
                )
            text = f"#{plan['id']} · {plan['name']}\n{details}"
            buttons = [InlineKeyboardButton(
                text="غیرفعال‌کردن" if active else "فعال‌کردن",
                callback_data=f"toggle:{plan['id']}",
            )]
            if plan["provider_key"] == "inventory":
                buttons.append(InlineKeyboardButton(text="افزودن موجودی", callback_data=f"stock:{plan['id']}"))
            if plan["pricing_mode"] == "per_gb":
                buttons.append(InlineKeyboardButton(text="تغییر نرخ‌ها", callback_data=f"rates:{plan['id']}"))
            toggle = InlineKeyboardMarkup(inline_keyboard=[buttons])
            await message.answer(text, reply_markup=toggle)

    @router.callback_query(F.data.startswith("rates:"))
    async def begin_edit_rates(
        callback: CallbackQuery, state: FSMContext, settings: Settings, db: Database,
    ) -> None:
        if not _has_role(callback.from_user.id, "technical", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            plan_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسهٔ پلن نامعتبر است.", show_alert=True)
            return
        plan = next((p for p in await db.list_plans(include_inactive=True) if int(p["id"]) == plan_id), None)
        if not plan or plan["pricing_mode"] != "per_gb":
            await callback.answer("پلن حجمی پیدا نشد.", show_alert=True)
            return
        await state.clear()
        await state.update_data(plan_id=plan_id)
        await state.set_state(VolumeRateWizard.lines)
        if isinstance(callback.message, Message):
            await callback.message.answer(
                f"نرخ‌های پلن «{plan['name']}» را هرکدام در یک خط بفرستید؛ قالب: حداقل GB نرخ‌تومان.\n"
                "نمونه:\n1 7000\n51 6000\nبرای لغو /cancel را بزنید."
            )
        await callback.answer()

    @router.message(Command("addcoupon"))
    async def admin_add_coupon(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) < 3 or len(parts) > 5:
            await message.answer(
                "فرمت: /addcoupon <کد> <درصد ۱ تا ۹۰> [سقف‌مصرف؛ صفر=نامحدود] [روزاعتبار]\n"
                "هر کد برای هر کاربر یک بار قابل استفاده است."
            )
            return
        try:
            percent = int(_normalize_digits(parts[2]))
            max_redemptions = int(_normalize_digits(parts[3])) if len(parts) >= 4 else 0
            valid_days = int(_normalize_digits(parts[4])) if len(parts) >= 5 else None
        except ValueError:
            await message.answer("درصد، سقف‌مصرف و روزاعتبار باید عدد صحیح باشند.")
            return
        try:
            coupon_id = await db.add_coupon(
                parts[1], percent, max_redemptions, valid_days, message.from_user.id
            )
        except ValueError as exc:
            reasons = {
                "invalid_coupon_code": "کد باید ۳ تا ۳۲ نویسه از حروف انگلیسی، عدد، خط تیره یا زیرخط باشد.",
                "invalid_coupon_percent": "درصد تخفیف باید بین ۱ تا ۹۰ باشد.",
                "invalid_coupon_limit": "سقف مصرف نمی‌تواند منفی باشد.",
                "invalid_coupon_days": "روزاعتبار باید بین ۱ تا ۳۶۵۰ باشد.",
                "coupon_exists": "این کد قبلاً ساخته شده است.",
            }
            await message.answer(reasons.get(str(exc), "ساخت کد تخفیف انجام نشد."))
            return
        limit_text = "نامحدود" if max_redemptions == 0 else str(max_redemptions)
        expiry_text = "بدون انقضا" if valid_days is None else f"{valid_days} روز"
        await message.answer(
            f"کد تخفیف #{coupon_id} ساخته شد: {parts[1].upper()} · {percent}% · "
            f"سقف مصرف: {limit_text} · اعتبار: {expiry_text}"
        )

    @router.message(Command("coupons"))
    async def admin_coupons(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        coupons = await db.coupons_for_admin()
        if not coupons:
            await message.answer("کدی ساخته نشده است. برای ساخت /addcoupon را بزنید.")
            return
        for coupon in coupons:
            uses = int(coupon.get("reserved_uses") or 0)
            paid_uses = int(coupon.get("paid_uses") or 0)
            cap = int(coupon["max_redemptions"])
            cap_text = "نامحدود" if cap == 0 else str(cap)
            expires = str(coupon["expires_at"])[:10] if coupon["expires_at"] else "بدون انقضا"
            active = "فعال" if int(coupon["active"]) else "غیرفعال"
            await message.answer(
                f"{coupon['code']} · {coupon['discount_percent']}% · {active}\n"
                f"مصرف قطعی: {paid_uses} · رزرو/پرداخت‌نشده: {max(0, uses - paid_uses)} از {cap_text}\n"
                f"انقضا: {expires}"
            )

    @router.message(Command("disablecoupon"))
    async def admin_disable_coupon(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("فرمت: /disablecoupon <کد>")
            return
        disabled = await db.disable_coupon(parts[1], message.from_user.id)
        await message.answer("کد غیرفعال شد." if disabled else "این کد پیدا نشد.")

    @router.callback_query(F.data.startswith("toggle:"))
    async def toggle_plan(callback: CallbackQuery, settings: Settings, db: Database) -> None:
        if not _has_role(callback.from_user.id, "technical", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            plan_id = int((callback.data or "").split(":", 1)[1])
            active = await db.toggle_plan(plan_id, callback.from_user.id)
        except (ValueError, IndexError):
            await callback.answer("شناسه نامعتبر است.", show_alert=True)
            return
        except LookupError:
            await callback.answer("پلن پیدا نشد.", show_alert=True)
            return
        if callback.message:
            await callback.message.answer("پلن فعال شد." if active else "پلن غیرفعال شد.")
        await callback.answer()

    @router.message(Command("orders"))
    async def pending_orders(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        orders = await db.pending_orders()
        if not orders:
            await message.answer("سفارشی برای بررسی ندارید.")
            return
        for order in orders:
            username = f"@{order['username']}" if order.get("username") else "—"
            await message.answer(
                f"سفارش #{order['id']} · {order['plan_name']}\n"
                f"روش پرداخت: {'کیف‌پول بله' if order.get('payment_method') == 'bale' else 'کارت‌به‌کارت'}\n"
                f"{_admin_amount_summary(order)}\n"
                f"کاربر: {username} ({order['user_id']}) · {order['created_at']}",
                reply_markup=_order_actions(int(order["id"]), allow_reject=order.get("payment_method") != "bale"),
            )

    @router.message(Command("resellerrequests"))
    async def reseller_requests(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        requests = await db.reseller_applications()
        if not requests:
            await message.answer("درخواست نمایندگیِ در انتظار ندارید.")
            return
        for request in requests:
            username = f"@{request['username']}" if request.get("username") else "ثبت‌نشده"
            await message.answer(
                f"درخواست نمایندگی · کاربر {request['user_id']} ({username})\n"
                f"تاریخ: {request['submitted_at']}\n"
                f"تأیید: /resellerapprove {request['user_id']} <درصد>\n"
                f"رد: /resellerreject {request['user_id']}"
            )

    @router.message(Command("resellerapprove"))
    async def approve_reseller(message: Message, settings: Settings, db: Database, bot: Bot) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            await message.answer("فرمت: /resellerapprove <شناسه کاربر> <درصد تخفیف ۱ تا ۹۰>")
            return
        user_id, percent = int(parts[1]), int(parts[2])
        try:
            approved = await db.approve_reseller_application(user_id, message.from_user.id, percent)
        except ValueError:
            await message.answer("درصد تخفیف باید بین ۱ تا ۹۰ باشد.")
            return
        if not approved:
            await message.answer("درخواست در صف نیست یا قبلاً بررسی شده است.")
            return
        try:
            await bot.send_message(user_id, f"درخواست نمایندگی شما تأیید شد. تخفیف پایه: {percent}٪.")
        except TelegramAPIError:
            log.info("Reseller approval notification did not reach user %s", user_id)
        await message.answer("نماینده فعال شد و تخفیف پایه اعمال شد.")

    @router.message(Command("resellerreject"))
    async def reject_reseller(message: Message, settings: Settings, db: Database, bot: Bot) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            await message.answer("فرمت: /resellerreject <شناسه کاربر>")
            return
        user_id = int(parts[1])
        if not await db.reject_reseller_application(user_id, message.from_user.id):
            await message.answer("درخواست در صف نیست یا قبلاً بررسی شده است.")
            return
        try:
            await bot.send_message(user_id, "درخواست نمایندگی شما این‌بار تأیید نشد. برای اطلاعات بیشتر با پشتیبانی تماس بگیرید.")
        except TelegramAPIError:
            log.info("Reseller rejection notification did not reach user %s", user_id)
        await message.answer("درخواست رد شد.")

    @router.message(Command("resellerdiscount"))
    async def reseller_discount(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) not in {3, 4} or not all(part.isdigit() for part in parts[1:]):
            await message.answer("فرمت: /resellerdiscount <شناسه کاربر> <درصد ۰ تا ۹۰> [شناسه پلن]؛ صفر در پلن یعنی حذف تخفیف اختصاصی.")
            return
        user_id, percent = int(parts[1]), int(parts[2])
        try:
            if len(parts) == 4:
                success = await db.set_reseller_plan_discount(user_id, int(parts[3]), percent, message.from_user.id)
            else:
                success = await db.set_reseller_discount(user_id, percent, message.from_user.id)
        except ValueError:
            await message.answer("درصد عمومی نماینده ۱ تا ۹۰ است؛ تخفیف اختصاصی پلن ۰ تا ۹۰ است و صفر، override را حذف می‌کند.")
            return
        await message.answer("تخفیف ذخیره شد." if success else "نمایندهٔ فعال یا پلن پیدا نشد.")

    @router.message(Command("resellerdisable"))
    async def disable_reseller(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            await message.answer("فرمت: /resellerdisable <شناسه کاربر>")
            return
        disabled = await db.disable_reseller(int(parts[1]), message.from_user.id)
        await message.answer("نمایندگی غیرفعال شد." if disabled else "نمایندهٔ فعال پیدا نشد.")

    @router.message(Command("resellercommission"))
    async def reseller_commission(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split()
        if len(parts) != 3 or not all(part.isdigit() for part in parts[1:]):
            await message.answer("فرمت: /resellercommission <شناسه کاربر> <درصد پورسانت ۰ تا ۹۰>")
            return
        user_id, percent = int(parts[1]), int(parts[2])
        try:
            changed = await db.set_reseller_commission(user_id, percent, message.from_user.id)
        except ValueError:
            await message.answer("درصد پورسانت باید بین صفر تا ۹۰ باشد.")
            return
        await message.answer("درصد پورسانت ذخیره شد." if changed else "نمایندهٔ فعال پیدا نشد.")

    @router.message(Command("stats"))
    async def admin_stats(message: Message, settings: Settings, db: Database) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "finance", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        stats = await db.stats()
        await message.answer(
            f"کاربران: {stats['users']}\n"
            f"سفارش‌های تأییدشده: {stats['paid_orders']}\n"
            f"فروش تأییدشده: {_price(stats['revenue'])}\n"
            f"رسیدهای منتظر بررسی: {stats['pending']}\n"
            f"موجودی کل: {stats['stock']}"
        )

    @router.message(Command("tickets"))
    async def admin_tickets(
        message: Message, settings: Settings, db: Database, secret_box: SecretBox,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "support", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        tickets = await db.open_support_tickets(limit=30)
        if not tickets:
            await message.answer("تیکت بازی وجود ندارد.")
            return
        for ticket in tickets:
            try:
                last_body = secret_box.decrypt(str(ticket["last_body_ciphertext"]))
            except ValueError:
                log.error("Could not decrypt support ticket %s in admin inbox", ticket["id"])
                last_body = "[متن پیام قابل رمزگشایی نیست]"
            username = f"@{ticket['username']}" if ticket.get("username") else "ثبت نشده"
            last_sender = "پشتیبانی" if _is_staff(int(ticket["last_sender_id"] or 0), settings) else "مشتری"
            await message.answer(
                f"تیکت #{ticket['id']} · کاربر {username} ({ticket['user_id']})\n"
                f"آخرین پیام از {last_sender} · {ticket['last_message_at']}\n"
                f"{last_body[:1300]}\n\n"
                f"/ticket {ticket['id']} · /ticketreply {ticket['id']} <متن> · /ticketclose {ticket['id']}"
            )

    @router.message(Command("ticketreply"))
    async def admin_ticket_reply(
        message: Message, settings: Settings, db: Database, secret_box: SecretBox, bot: Bot,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "support", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3:
            await message.answer("فرمت: /ticketreply <شناسهٔ تیکت> <متن پاسخ>")
            return
        try:
            ticket_id = int(_normalize_digits(parts[1]))
        except ValueError:
            await message.answer("شناسهٔ تیکت باید عددی باشد.")
            return
        body = parts[2].strip()
        if not body or len(body) > 3000:
            await message.answer("متن پاسخ باید بین ۱ تا ۳۰۰۰ نویسه باشد.")
            return
        ticket = await db.reply_to_ticket_as_admin(
            ticket_id, message.from_user.id, secret_box.encrypt(body)
        )
        if not ticket:
            await message.answer("تیکت باز پیدا نشد. فهرست را با /tickets تازه کنید.")
            return
        try:
            await bot.send_message(
                int(ticket["user_id"]),
                f"پاسخ پشتیبانی برای تیکت #{ticket_id}:\n\n{body}\n\nبرای ادامه: /supportreply {ticket_id} <پیام>",
            )
        except TelegramAPIError:
            await message.answer("پاسخ در سابقهٔ تیکت ذخیره شد، اما ارسال تلگرامی ناموفق بود.")
            log.warning("Could not deliver reply for support ticket %s", ticket_id)
            return
        await message.answer(f"پاسخ در تیکت #{ticket_id} ذخیره و برای مشتری ارسال شد.")

    @router.message(Command("ticketclose"))
    async def admin_close_ticket(
        message: Message, settings: Settings, db: Database, bot: Bot,
    ) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "support", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("فرمت: /ticketclose <شناسهٔ تیکت>")
            return
        try:
            ticket_id = int(_normalize_digits(parts[1]))
        except ValueError:
            await message.answer("شناسهٔ تیکت باید عددی باشد.")
            return
        ticket = await db.close_support_ticket(ticket_id, message.from_user.id)
        if not ticket:
            await message.answer("تیکت باز پیدا نشد یا قبلاً بسته شده است.")
            return
        try:
            await bot.send_message(int(ticket["user_id"]), f"تیکت پشتیبانی #{ticket_id} بسته شد. برای درخواست تازه از دکمهٔ «پشتیبانی» استفاده کنید.")
        except TelegramAPIError:
            log.warning("Could not notify user about closed support ticket %s", ticket_id)
        await message.answer(f"تیکت #{ticket_id} بسته شد.")

    @router.message(Command("reply"))
    async def admin_reply(message: Message, settings: Settings, bot: Bot) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "support", settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3 or not parts[1].isdigit():
            await message.answer("فرمت: /reply <شناسهٔ کاربر> <متن پیام>")
            return
        text = parts[2].strip()
        if not text or len(text) > 3500:
            await message.answer("متن پاسخ باید بین ۱ تا ۳۵۰۰ نویسه باشد.")
            return
        try:
            await bot.send_message(int(parts[1]), "پیام پشتیبانی:\n\n" + text)
        except TelegramAPIError:
            await message.answer("ارسال پاسخ ناموفق بود؛ کاربر باید ابتدا ربات را باز کرده باشد.")
            return
        await message.answer("پاسخ ارسال شد.")

    @router.message(Command("cancel"))
    async def cancel_wizard(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _is_staff(message.from_user.id, settings):
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        await state.clear()
        await message.answer("ویزارد لغو شد.")

    @router.message(PlanWizard.name)
    async def plan_name(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        name = (message.text or "").strip()
        if not name or len(name) > 60 or name.startswith("/"):
            await message.answer("نام معتبر بین ۱ تا ۶۰ نویسه بفرستید.")
            return
        await state.update_data(plan_name=name)
        await state.set_state(PlanWizard.description)
        await message.answer("توضیح پلن را بفرستید (حداکثر ۳۵۰ نویسه). برای توضیح خالی، یک خط تیره بفرستید.")

    @router.message(PlanWizard.description)
    async def plan_description(message: Message, state: FSMContext, settings: Settings) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        description = (message.text or "").strip()
        if description == "-":
            description = ""
        if len(description) > 350 or description.startswith("/"):
            await message.answer("توضیح باید حداکثر ۳۵۰ نویسه باشد.")
            return
        await state.update_data(plan_description=description)
        await state.set_state(PlanWizard.price)
        await message.answer("قیمت را به تومان و به‌صورت عدد وارد کنید.")

    @router.message(PlanWizard.price)
    async def plan_price(message: Message, state: FSMContext, settings: Settings, db: Database) -> None:
        raw = _normalize_digits(message.text or "")
        if not re.fullmatch(r"\d{1,12}", raw):
            await message.answer("قیمت را فقط به شکل عددی وارد کنید.")
            return
        amount = int(raw)
        if amount <= 0:
            await message.answer("قیمت باید بیشتر از صفر باشد.")
            return
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        data = await state.get_data()
        plan_id = await db.add_plan(
            str(data["plan_name"]),
            str(data.get("plan_description", "")),
            amount,
            message.from_user.id,
            provider_key=str(data.get("provider_key", "inventory")),
            duration_days=int(data.get("duration_days", 30)),
            data_limit_gb=int(data.get("data_limit_gb", 0)),
        )
        await state.clear()
        if data.get("provider_key", "inventory") == "inventory":
            await message.answer(f"پلن #{plan_id} ساخته شد. با /addstock {plan_id} کانفیگ اضافه کنید.")
        else:
            await message.answer(f"محصول پنلی #{plan_id} ساخته شد و از پنل {data['provider_key']} سرویس می‌سازد.")

    @router.message(StockWizard.lines)
    async def add_stock_lines(message: Message, state: FSMContext, settings: Settings, db: Database, secret_box: SecretBox) -> None:
        if not message.from_user or not _has_role(message.from_user.id, "technical", settings):
            await state.clear()
            await message.answer("اجازهٔ دسترسی ندارید.")
            return
        try:
            lines = _stock_lines(message.text or "")
        except ValueError as exc:
            await message.answer(str(exc))
            return
        data = await state.get_data()
        plan_id = int(data["plan_id"])
        items = [(secret_box.encrypt(line), secret_box.fingerprint(line)) for line in lines]
        try:
            added, duplicates = await db.add_stock(plan_id, items, message.from_user.id)
        except ValueError:
            await state.clear()
            await message.answer("این پلن موجودی دستی ندارد و مستقیماً از پنل ساخته می‌شود.")
            return
        except LookupError:
            await state.clear()
            await message.answer("پلن حذف شده است؛ ویزارد لغو شد.")
            return
        await state.clear()
        await message.answer(f"موجودی افزوده شد: {added} کانفیگ. تکراری نادیده گرفته شد: {duplicates}.")

    @router.callback_query(F.data.startswith("order:show:"))
    async def show_receipt(callback: CallbackQuery, settings: Settings, db: Database, secret_box: SecretBox, bot: Bot) -> None:
        if not _has_role(callback.from_user.id, "finance", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            order_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        order = await db.order_for_admin(order_id)
        if not order or order["status"] != "pending_review":
            await callback.answer("رسید دیگر در انتظار بررسی نیست.", show_alert=True)
            return
        if order.get("payment_method") == "bale":
            paid_at = str(order.get("bale_paid_at") or "ثبت نشده")
            charge_id = str(order.get("bale_telegram_charge_id") or "ثبت نشده")
            text = (
                f"پرداخت کیف‌پولی بله · سفارش #{order_id}\n"
                f"کاربر: {order['user_id']}\nپلن: {order['plan_name']}\n"
                f"{_admin_amount_summary(order)}\nوضعیت تراکنش: {order.get('bale_payment_state') or 'نامشخص'}\n"
                f"زمان پرداخت: {paid_at}\nشناسه تراکنش: {charge_id}"
            )
            await bot.send_message(
                callback.from_user.id,
                text[:3900],
                reply_markup=_order_actions(order_id, allow_reject=False),
            )
            await callback.answer("جزئیات پرداخت بله برایتان ارسال شد.")
            return
        if not order.get("receipt_ciphertext"):
            await callback.answer("رسید این سفارش در دسترس نیست.", show_alert=True)
            return
        receipt = secret_box.decrypt(str(order["receipt_ciphertext"]))
        caption = (
            f"رسید سفارش #{order_id}\nکاربر: {order['user_id']}\n"
            f"پلن: {order['plan_name']}\n{_admin_amount_summary(order)}"
        )
        if order["receipt_kind"] == "photo":
            await bot.send_photo(callback.from_user.id, receipt, caption=caption[:1000], reply_markup=_order_actions(order_id))
        else:
            await bot.send_message(callback.from_user.id, caption + "\n\nرسید/کد پیگیری:\n" + receipt, reply_markup=_order_actions(order_id))
        await callback.answer("رسید برایتان ارسال شد.")

    @router.callback_query(F.data.startswith("order:approve:"))
    async def approve_order(callback: CallbackQuery, settings: Settings, db: Database, secret_box: SecretBox, bot: Bot) -> None:
        if not _has_role(callback.from_user.id, "finance", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            order_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        pending = await db.order_for_admin(order_id)
        if not pending or pending["status"] != "pending_review":
            await callback.answer("سفارش قبلاً پردازش شده است.", show_alert=True)
            return

        panel_order_flow = pending["provider_key"] != "inventory"
        if panel_order_flow:
            panel_order = await db.claim_panel_order(order_id, callback.from_user.id)
            if not panel_order:
                await callback.answer("این سفارش در حال پردازش است یا قبلاً تحویل شده.", show_alert=True)
                return
            await callback.answer("در حال ساخت سرویس در پنل…")
            try:
                provisioner = provisioner_for(str(panel_order["provider_key"]), settings.panel_configs)
                service = await provisioner.provision(
                    ProvisionRequest(
                        order_id=order_id,
                        username=str(panel_order["panel_username"]),
                        duration_days=int(panel_order["duration_days"]),
                        data_limit_gb=int(panel_order["data_limit_gb"]),
                    )
                )
                if not service.link or len(service.link) > 3000 or "\x00" in service.link:
                    raise PanelError("service_link_invalid")
                approved = await db.complete_panel_order(
                    order_id,
                    callback.from_user.id,
                    secret_box.encrypt(service.link),
                )
                if not approved:
                    await db.fail_panel_order(order_id, "completion_conflict")
                    await bot.send_message(
                        callback.from_user.id,
                        f"ساخت سرویس سفارش #{order_id} انجام شد، ولی ثبت نهایی آن کامل نشد. سفارش هنوز تأیید نشده؛ چند دقیقه بعد همین دکمه را دوباره بزنید.",
                    )
                    return
            except PanelError as exc:
                await db.fail_panel_order(order_id, exc.code)
                await bot.send_message(
                    callback.from_user.id,
                    f"سرویس سفارش #{order_id} ساخته نشد و سفارش تأیید نشده است. خطای امن: {exc.code}. پس از رفع تنظیمات پنل، همین سفارش را دوباره تأیید کنید.",
                )
                log.warning("Panel provisioning failed: order=%s provider=%s code=%s", order_id, panel_order["provider_key"], exc.code)
                return
            except Exception as exc:
                await db.fail_panel_order(order_id, "internal_error")
                await bot.send_message(
                    callback.from_user.id,
                    f"سرویس سفارش #{order_id} ساخته نشد و سفارش تأیید نشده است. خطای داخلی ثبت شد؛ پس از بررسی لاگ، همین سفارش را دوباره تأیید کنید.",
                )
                log.error(
                    "Unexpected panel provisioning failure: order=%s provider=%s exception=%s",
                    order_id,
                    panel_order["provider_key"],
                    type(exc).__name__,
                )
                return
            config = service.link
            order = approved
            result = "پرداخت تأیید شد و سرویس پنل تحویل داده شد."
            delivery = f"پرداخت سفارش #{order_id} تأیید شد.\nپلن: {order['plan_name']}\n\n{config}"
        else:
            order = await db.approve_order(order_id, callback.from_user.id)
            if not order:
                await callback.answer("سفارش قبلاً پردازش شده یا موجودی آن در دسترس نیست.", show_alert=True)
                return
            config = secret_box.decrypt(str(order["ciphertext"]))
            delivery = f"پرداخت سفارش #{order_id} تأیید شد.\nپلن: {order['plan_name']}\n\n{config}"
            result = "پرداخت تأیید شد و سرویس تحویل داده شد."
        try:
            await bot.send_message(int(order["user_id"]), delivery)
        except TelegramAPIError:
            result = "پرداخت تأیید شد؛ ارسال پیام به کاربر ناموفق بود. پس از شروع دوبارهٔ ربات، سرویس از «سرویس‌های من» قابل دریافت است."
            log.warning("Could not deliver service for order %s to user %s", order_id, order["user_id"])
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
        if not panel_order_flow:
            await callback.answer("تأیید شد.")
        await bot.send_message(callback.from_user.id, result)

    @router.callback_query(F.data.startswith("order:reject:"))
    async def reject_order(callback: CallbackQuery, settings: Settings, db: Database, bot: Bot) -> None:
        if not _has_role(callback.from_user.id, "finance", settings):
            await callback.answer("اجازه ندارید.", show_alert=True)
            return
        try:
            order_id = int((callback.data or "").rsplit(":", 1)[1])
        except (ValueError, IndexError):
            await callback.answer("شناسه سفارش نامعتبر است.", show_alert=True)
            return
        order = await db.reject_order(order_id, callback.from_user.id)
        if not order:
            pending = await db.order_for_admin(order_id)
            if pending and pending.get("payment_method") == "bale" and pending.get("status") == "pending_review":
                await callback.answer("این سفارش با بله پرداخت شده است؛ تا زمان پشتیبانی از بازپرداخت، رد مالی غیرفعال است.", show_alert=True)
            else:
                await callback.answer("سفارش قبلاً پردازش شده است.", show_alert=True)
            return
        try:
            await bot.send_message(int(order["user_id"]), f"رسید سفارش #{order_id} تأیید نشد. برای پیگیری با پشتیبانی تماس بگیرید.")
        except TelegramAPIError:
            log.warning("Could not notify user about rejected order %s", order_id)
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
        await callback.answer("سفارش رد شد و موجودی آزاد شد.")

    @router.message(F.photo)
    async def photo_receipt(message: Message, bot: Bot, settings: Settings, db: Database, secret_box: SecretBox) -> None:
        if not message.from_user:
            return
        order = await db.awaiting_order(message.from_user.id)
        if not order:
            await message.answer("سفارش بازی برای دریافت رسید پیدا نشد.")
            return
        photo = message.photo[-1]
        if photo.file_size and photo.file_size > 8 * 1024 * 1024:
            await message.answer("حجم عکس زیاد است؛ تصویر کوچک‌تر یا کد پیگیری متنی بفرستید.")
            return
        ciphertext = secret_box.encrypt(photo.file_id)
        caption = (message.caption or "").strip()[:500]
        note_ciphertext = secret_box.encrypt(caption) if caption else None
        result = await db.submit_receipt(
            int(order["id"]), message.from_user.id, "photo", ciphertext, note_ciphertext
        )
        if result != "submitted":
            await message.answer(
                "برای این سفارش روش بله انتخاب شده است؛ برای رسید دستی ابتدا «کارت‌به‌کارت» را انتخاب کنید."
                if result == "payment_method_bale"
                else "این سفارش دیگر منتظر رسید نیست یا مهلتش تمام شده است."
            )
            return
        await message.answer("رسید ثبت شد و برای بررسی به مدیر فرستاده شد.")
        await _notify_admins_of_receipt(bot, settings, db, secret_box, int(order["id"]))

    @router.message(F.text)
    async def text_receipt_or_fallback(message: Message, bot: Bot, settings: Settings, db: Database, secret_box: SecretBox) -> None:
        if not message.from_user:
            return
        text = (message.text or "").strip()
        if text.startswith("/"):
            return
        order = await db.awaiting_order(message.from_user.id)
        if order:
            if not text or len(text) > 500:
                await message.answer("کد پیگیری باید حداکثر ۵۰۰ نویسه باشد؛ یا عکس رسید را بفرستید.")
                return
            result = await db.submit_receipt(int(order["id"]), message.from_user.id, "text", secret_box.encrypt(text))
            if result != "submitted":
                await message.answer(
                    "برای این سفارش روش بله انتخاب شده است؛ برای رسید دستی ابتدا «کارت‌به‌کارت» را انتخاب کنید."
                    if result == "payment_method_bale"
                    else "این سفارش دیگر منتظر رسید نیست یا مهلتش تمام شده است."
                )
                return
            await message.answer("کد/متن رسید ثبت شد و برای بررسی به مدیر فرستاده شد.")
            await _notify_admins_of_receipt(bot, settings, db, secret_box, int(order["id"]))
            return
        await message.answer("از منوی پایین گزینهٔ موردنظر را انتخاب کنید یا /help را بزنید.", reply_markup=main_keyboard())

    @router.message()
    async def unsupported_message(message: Message) -> None:
        await message.answer("برای ادامه، از دکمه‌های منو استفاده کنید یا /help را بزنید.", reply_markup=main_keyboard())

    return router

