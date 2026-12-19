from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .bale import BaleApiError, BaleClient
from .config import Settings
from .db import Database


log = logging.getLogger(__name__)


async def _notify_finance(
    bot: Bot,
    settings: Settings,
    text: str,
    order_id: int | None = None,
) -> None:
    markup = None
    if order_id is not None:
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ بررسی و تحویل", callback_data=f"order:approve:{order_id}")],
            [InlineKeyboardButton(text="جزئیات پرداخت", callback_data=f"order:show:{order_id}")],
        ])
    for admin_id in settings.ids_for_role("finance"):
        try:
            await bot.send_message(admin_id, text[:3500], reply_markup=markup)
        except Exception:
            log.warning("Could not notify finance role about a Bale payment event")


async def process_bale_update(
    update: dict[str, Any],
    client: BaleClient,
    db: Database,
    telegram_bot: Bot,
    settings: Settings,
) -> None:
    pre_checkout = update.get("pre_checkout_query")
    if isinstance(pre_checkout, dict):
        payer = pre_checkout.get("from") or {}
        payload = str(pre_checkout.get("invoice_payload") or "")
        amount = pre_checkout.get("total_amount")
        query_id = str(pre_checkout.get("id") or "")
        if not query_id:
            log.warning("Ignoring malformed Bale pre-checkout update without query id")
            return
        valid = False
        if (
            payload and isinstance(payer, dict)
            and isinstance(payer.get("id"), int) and not isinstance(payer.get("id"), bool)
            and isinstance(amount, int) and not isinstance(amount, bool)
        ):
            try:
                valid = await asyncio.wait_for(
                    db.validate_bale_pre_checkout(
                        hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                        int(payer["id"]),
                        str(pre_checkout.get("currency") or ""),
                        amount,
                    ),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                log.warning("Bale pre-checkout validation exceeded its response budget")
            except Exception as exc:
                log.error("Bale pre-checkout validation failed: exception=%s", type(exc).__name__)
        try:
            await client.answer_pre_checkout(
                query_id,
                ok=valid,
                error_message=None if valid else "این صورتحساب معتبر یا فعال نیست؛ از ربات فروش صورتحساب تازه بگیرید.",
            )
        except BaleApiError:
            # The query has a short lifetime. Do not retry an already-expired
            # pre-checkout update forever and block newer payment updates.
            log.warning("Could not answer Bale pre-checkout query before timeout")
        return

    message = update.get("message")
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if not isinstance(chat, dict) or chat.get("type") != "private" or not isinstance(sender, dict):
        return
    chat_id = chat.get("id")
    bale_user_id = sender.get("id")
    if not isinstance(chat_id, int) or not isinstance(bale_user_id, int):
        return

    text = str(message.get("text") or "")
    parts = text.split(maxsplit=1)
    if parts and parts[0].split("@", 1)[0] == "/start":
        if len(parts) != 2 or not 16 <= len(parts[1]) <= 64:
            await client.send_message(chat_id, "برای اتصال امن، ابتدا در ربات فروش دستور /baleconnect را بزنید و کد یک‌بارمصرف را اینجا بفرستید.")
            return
        code = parts[1].strip()
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        status, user_id = await db.consume_bale_link_code(code_hash, bale_user_id)
        if status == "linked" and user_id is not None:
            await client.send_message(chat_id, "اتصال حساب بله انجام شد. از ربات فروش، پرداخت بله را انتخاب کنید.")
            try:
                await telegram_bot.send_message(user_id, "حساب بله به ربات فروش متصل شد؛ حالا می‌توانید سفارش باز را با کیف‌پول بله پرداخت کنید.")
            except Exception:
                log.info("Telegram user %s could not be notified about Bale account linking", user_id)
        elif status == "already_linked":
            await client.send_message(chat_id, "برای این حساب تلگرام قبلاً یک حساب بله متصل شده است.")
        elif status == "bale_account_used":
            await client.send_message(chat_id, "این حساب بله قبلاً به حساب دیگری متصل شده است.")
        else:
            await client.send_message(chat_id, "کد اتصال نامعتبر یا منقضی شده است؛ از ربات فروش کد تازه بگیرید.")
        return

    payment = message.get("successful_payment")
    if not isinstance(payment, dict):
        return
    payload = str(payment.get("invoice_payload") or "")
    charge_id = str(payment.get("telegram_payment_charge_id") or "")
    provider_id = str(payment.get("provider_payment_charge_id") or "") or None
    if not payload or not charge_id:
        await _notify_finance(telegram_bot, settings, "پرداخت بله بدون payload یا شناسهٔ تراکنش دریافت شد؛ تحویل خودکار انجام نشد.")
        return
    result, info = await db.complete_bale_payment(
        hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        bale_user_id,
        str(payment.get("currency") or ""),
        int(payment.get("total_amount") or 0),
        charge_id,
        provider_id,
    )
    if result in {"paid", "duplicate"} and info is not None:
        order_id = int(info["order_id"])
        if result == "paid":
            try:
                await telegram_bot.send_message(
                    int(info["user_id"]),
                    f"پرداخت بله برای سفارش #{order_id} تأیید شد. سفارش برای ساخت/تحویل سرویس در صف بررسی مالی قرار گرفت.",
                )
            except Exception:
                log.info("Buyer notification failed for Bale order %s", order_id)
            await _notify_finance(
                telegram_bot,
                settings,
                f"پرداخت کیف‌پولی بله تأیید شد.\nسفارش #{order_id} · {info['plan_name']}\nمبلغ: {int(info['amount_toman']):,} تومان\nبرای ساخت/تحویل، سفارش را بررسی کنید.",
                order_id,
            )
        return

    if result in {"late", "suspicious"} and info is not None:
        order_id = int(info["order_id"])
        try:
            await telegram_bot.send_message(
                int(info["user_id"]),
                f"پرداخت سفارش #{order_id} دریافت شد و برای تطبیق دستی به واحد مالی ارجاع شد. تا بررسی نهایی، پرداخت دیگری انجام ندهید.",
            )
        except Exception:
            log.info("Buyer notification failed for exceptional Bale order %s", order_id)
        await _notify_finance(
            telegram_bot,
            settings,
            f"پرداخت بله نیازمند تطبیق دستی است ({result}). سفارش #{order_id} را بررسی کنید؛ تحویل خودکار انجام نشد.",
            order_id,
        )
        return

    if result == "not_found":
        await _notify_finance(
            telegram_bot,
            settings,
            f"پرداخت موفق بله با صورتحساب ناشناس دریافت شد. شناسه تراکنش: {charge_id[:64]}. تا تطبیق دستی تحویل ندهید.",
        )


async def bale_polling_forever(
    client: BaleClient, db: Database, telegram_bot: Bot, settings: Settings
) -> None:
    try:
        await client.call("deleteWebhook", {})
    except BaleApiError:
        log.warning("Could not clear previous Bale webhook; polling will retry")
    offset: int | None = None
    while True:
        try:
            updates = await client.get_updates(offset)
            processing_failed = False
            for update in updates:
                update_id = update.get("update_id")
                try:
                    await process_bale_update(update, client, db, telegram_bot, settings)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Bale update processing failed; update will be retried")
                    processing_failed = True
                    break
                if isinstance(update_id, int):
                    offset = max(offset or 0, update_id + 1)
            if processing_failed:
                await asyncio.sleep(2)
            elif not updates:
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Bale polling failed; retrying shortly")
            await asyncio.sleep(5)
