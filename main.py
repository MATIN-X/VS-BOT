from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.types import MenuButtonWebApp, WebAppInfo
from aiogram.exceptions import TelegramAPIError

from vpnshop.config import Settings
from vpnshop.bale import BaleClient
from vpnshop.bale_worker import bale_polling_forever
from vpnshop.db import Database
from vpnshop.handlers import Dependencies, build_router
from vpnshop.security import SecretBox
from vpnshop.webapp import create_web_app


log = logging.getLogger("vpnshop")


async def _expire_orders_forever(db: Database) -> None:
    while True:
        try:
            count = await db.expire_unpaid_orders()
            if count:
                log.info("Expired %s unpaid orders", count)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Order expiry job failed")
        await asyncio.sleep(60)


def _dispatcher(
    settings: Settings, db: Database, secret_box: SecretBox, bale_client: BaleClient | None = None
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(Dependencies(settings, db, secret_box, bale_client)))
    dispatcher["settings"] = settings
    dispatcher["db"] = db
    dispatcher["secret_box"] = secret_box
    return dispatcher


async def _run_polling(
    bot: Bot, dispatcher: Dispatcher, settings: Settings, db: Database, secret_box: SecretBox,
    bale_client: BaleClient | None,
) -> None:
    # Telegram permits getUpdates only when no webhook is configured.
    await bot.delete_webhook(drop_pending_updates=False)
    app = create_web_app(settings, db, secret_box, bot, bale_client)
    runner = web.AppRunner(app, access_log=None)
    expiry_task: asyncio.Task | None = None
    try:
        await runner.setup()
        web_site = web.TCPSite(
            runner, settings.web_bind_host, settings.web_bind_port, ssl_context=settings.web_ssl_context()
        )
        await web_site.start()
        log.info("Website/Mini App listening on %s:%s", settings.web_bind_host, settings.web_bind_port)
        expiry_task = asyncio.create_task(_expire_orders_forever(db), name="expire-orders")
        await dispatcher.start_polling(
            bot,
            settings=settings,
            db=db,
            secret_box=secret_box,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        if expiry_task is not None:
            expiry_task.cancel()
            await asyncio.gather(expiry_task, return_exceptions=True)
        await runner.cleanup()


async def _run_webhook(
    bot: Bot, dispatcher: Dispatcher, settings: Settings, db: Database, secret_box: SecretBox,
    bale_client: BaleClient | None,
) -> None:
    app = create_web_app(settings, db, secret_box, bot, bale_client)
    SimpleRequestHandler(
        dispatcher=dispatcher,
        bot=bot,
        secret_token=settings.webhook_secret,
    ).register(app, path=settings.webhook_path)
    setup_application(app, dispatcher, bot=bot)

    runner = web.AppRunner(app, access_log=None)
    expiry_task = asyncio.create_task(_expire_orders_forever(db), name="expire-orders")
    try:
        await runner.setup()
        ssl_context = settings.webhook_ssl_context()
        site = web.TCPSite(
            runner,
            settings.webhook_bind_host,
            settings.webhook_bind_port,
            ssl_context=ssl_context,
        )
        await site.start()
        public_webhook = settings.webhook_public_url + settings.webhook_path
        await bot.set_webhook(public_webhook, secret_token=settings.webhook_secret)
        log.info(
            "Webhook listening on %s:%s; local TLS=%s",
            settings.webhook_bind_host,
            settings.webhook_bind_port,
            bool(ssl_context),
        )
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stopped.set)
            except NotImplementedError:
                # Windows uses asyncio's default Ctrl+C handling.
                pass
        await stopped.wait()
    finally:
        expiry_task.cancel()
        await asyncio.gather(expiry_task, return_exceptions=True)
        try:
            await bot.delete_webhook(drop_pending_updates=False)
        except Exception:
            log.warning("Could not clear webhook during shutdown")
        await runner.cleanup()


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()
    db = Database(settings.db_path)
    await db.initialize()
    secret_box = SecretBox(settings.encryption_key)
    bot = Bot(token=settings.bot_token)
    bale_client = (
        BaleClient(settings.bale_bot_token, settings.bale_provider_token)
        if settings.bale_bot_token and settings.bale_provider_token
        else None
    )
    dispatcher = _dispatcher(settings, db, secret_box, bale_client)
    bale_task = None
    try:
        if settings.mini_app_url:
            try:
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(text="فروشگاه", web_app=WebAppInfo(url=settings.mini_app_url))
                )
            except TelegramAPIError:
                log.warning("Could not set Telegram Mini App menu button; check MINI_APP_URL and BotFather domain")
        if bale_client is not None:
            bale_task = asyncio.create_task(
                bale_polling_forever(bale_client, db, bot, settings), name="bale-polling"
            )
            log.info("Bale wallet payment polling enabled")
        else:
            log.info("Bale wallet payment is disabled; set Bale bot and provider tokens to enable it")
        if settings.bot_mode == "webhook":
            await _run_webhook(bot, dispatcher, settings, db, secret_box, bale_client)
        else:
            await _run_polling(bot, dispatcher, settings, db, secret_box, bale_client)
    finally:
        if bale_task is not None:
            bale_task.cancel()
            await asyncio.gather(bale_task, return_exceptions=True)
        if bale_client is not None:
            await bale_client.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
