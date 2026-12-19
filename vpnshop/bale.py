from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp


log = logging.getLogger(__name__)


class BaleApiError(RuntimeError):
    def __init__(self, error_code: int | None = None) -> None:
        super().__init__("Bale API request failed")
        self.error_code = error_code


class BaleClient:
    """Minimal HTTPS client for the independent Bale bot and wallet API."""

    def __init__(self, bot_token: str, provider_token: str) -> None:
        self._bot_token = bot_token
        self._provider_token = provider_token
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()

    async def _get_session(self) -> aiohttp.ClientSession:
        async with self._session_lock:
            if self._session is None or self._session.closed:
                timeout = aiohttp.ClientTimeout(total=40, connect=8, sock_read=35)
                self._session = aiohttp.ClientSession(timeout=timeout, raise_for_status=False)
            return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def call(
        self, method: str, payload: dict[str, Any], *, timeout_seconds: float | None = None
    ) -> Any:
        if not method.isascii() or not method.isalnum():
            raise ValueError("Invalid Bale API method")
        session = await self._get_session()
        url = f"https://tapi.bale.ai/bot{self._bot_token}/{method}"
        timeout = None
        if timeout_seconds is not None:
            timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=min(2.0, timeout_seconds), sock_read=min(3.0, timeout_seconds))
        try:
            async with session.post(url, json=payload, allow_redirects=False, timeout=timeout) as response:
                if response.status != 200:
                    log.warning("Bale API %s returned HTTP %s", method, response.status)
                    raise BaleApiError()
                raw = await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            log.warning("Bale API %s request failed", method)
            raise BaleApiError() from None

        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            log.warning("Bale API %s returned invalid JSON", method)
            raise BaleApiError() from None
        if not isinstance(body, dict) or body.get("ok") is not True:
            code = body.get("error_code") if isinstance(body, dict) else None
            log.warning("Bale API %s rejected request with code %s", method, code)
            raise BaleApiError(code if isinstance(code, int) else None)
        return body.get("result")

    async def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": 25, "limit": 100}
        if offset is not None:
            payload["offset"] = offset
        result = await self.call("getUpdates", payload)
        if not isinstance(result, list):
            raise BaleApiError()
        return [item for item in result if isinstance(item, dict)]

    async def send_message(self, chat_id: int, text: str) -> None:
        await self.call("sendMessage", {"chat_id": chat_id, "text": text[:4000]})

    async def send_invoice(
        self,
        *,
        chat_id: int,
        title: str,
        description: str,
        payload: str,
        amount_irr: int,
    ) -> None:
        if not 1 <= amount_irr <= 2_147_483_647:
            raise ValueError("Bale invoice amount is outside the supported range")
        await self.call(
            "sendInvoice",
            {
                "chat_id": chat_id,
                "title": title[:32] or "VPN",
                "description": description[:255] or "VPN service",
                "payload": payload,
                "provider_token": self._provider_token,
                "currency": "IRR",
                "prices": [{"label": title[:32] or "VPN", "amount": amount_irr}],
            },
        )

    async def answer_pre_checkout(self, query_id: str, *, ok: bool, error_message: str | None = None) -> None:
        payload: dict[str, Any] = {"pre_checkout_query_id": query_id, "ok": ok}
        if not ok:
            payload["error_message"] = (error_message or "پرداخت قابل تأیید نیست.")[:200]
        # Bale pre-checkout queries expire quickly; keep the answer request below
        # the provider's 10-second response window even during network stalls.
        await self.call("answerPreCheckoutQuery", payload, timeout_seconds=6)
