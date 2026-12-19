from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp


class PanelError(RuntimeError):
    """An intentionally non-sensitive provider error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ProvisionRequest:
    order_id: int
    username: str
    duration_days: int
    data_limit_gb: int


@dataclass(frozen=True, slots=True)
class ProvisionedService:
    username: str
    link: str


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _url(base_url: str, path: str) -> str:
    if not path.startswith("/"):
        raise PanelError("invalid_endpoint")
    return base_url.rstrip("/") + path


def _expiry_unix(request: ProvisionRequest) -> int:
    return int((datetime.now(UTC) + timedelta(days=request.duration_days)).timestamp())


def _expiry_iso(request: ProvisionRequest) -> str:
    return (datetime.now(UTC) + timedelta(days=request.duration_days)).replace(microsecond=0).isoformat()


def _extract_link(body: Any) -> str | None:
    if isinstance(body, dict):
        for key in (
            "subscription_url", "subscriptionUrl", "subscription_link", "subscriptionLink",
            "subscription", "profile_url", "profileUrl", "sublink",
        ):
            value = body.get(key)
            if isinstance(value, str) and value.startswith(("https://", "http://")):
                return value
        for value in body.values():
            found = _extract_link(value)
            if found:
                return found
    elif isinstance(body, list):
        for value in body:
            found = _extract_link(value)
            if found:
                return found
    return None


def _unwrap(body: Any) -> Any:
    if isinstance(body, dict) and "success" in body:
        if body.get("success") is False:
            raise PanelError("panel_rejected")
        if "obj" in body:
            return body["obj"]
    return body


class PanelProvisioner:
    """Small provider client for one configured panel; TLS verification stays enabled."""

    def __init__(self, panel_key: str, config: dict[str, Any]) -> None:
        self.panel_key = panel_key
        self.config = config
        self.kind = str(config.get("type", ""))
        self.base_url = str(config.get("base_url", "")).rstrip("/")
        self.options = _mapping(config.get("options"))

    async def _request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        form_body: dict[str, str] | None = None,
        allow_statuses: tuple[int, ...] = (200, 201),
    ) -> tuple[int, Any]:
        try:
            async with session.request(
                method,
                _url(self.base_url, path),
                headers=headers,
                json=json_body,
                data=form_body,
                allow_redirects=False,
                ssl=True,
            ) as response:
                status = response.status
                if status not in allow_statuses:
                    return status, None
                if status == 204:
                    return status, None
                try:
                    return status, await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    raise PanelError("invalid_response") from None
        except asyncio.TimeoutError:
            raise PanelError("timeout") from None
        except aiohttp.ClientError:
            raise PanelError("network_error") from None

    async def _admin_token(self, session: aiohttp.ClientSession, *, marzneshin: bool = False) -> str:
        username = str(self.config.get("username", ""))
        password = str(self.config.get("password", ""))
        if not username or not password:
            raise PanelError("credentials_missing")
        path = str(self.options.get("token_path", "/api/admins/token" if marzneshin else "/api/admin/token"))
        status, body = await self._request(
            session,
            "POST",
            path,
            form_body={"username": username, "password": password},
            allow_statuses=(200,),
        )
        if status != 200:
            raise PanelError("authentication_failed" if status in {400, 401, 403} else f"http_{status}")
        obj = _unwrap(body)
        token = _mapping(obj).get("access_token") or _mapping(obj).get("token")
        if not isinstance(token, str) or not token:
            raise PanelError("token_missing")
        return token

    async def _existing_marzban_style(
        self,
        session: aiohttp.ClientSession,
        token: str,
        request: ProvisionRequest,
        *,
        path_template: str,
    ) -> ProvisionedService | None:
        path = path_template.format(username=quote(request.username, safe=""))
        status, body = await self._request(
            session,
            "GET",
            path,
            headers={"Authorization": f"Bearer {token}"},
            allow_statuses=(200, 404),
        )
        if status == 404:
            return None
        if status != 200:
            raise PanelError(f"http_{status}")
        link = _extract_link(_unwrap(body))
        if not link:
            raise PanelError("existing_user_link_missing")
        return ProvisionedService(request.username, link)

    async def provision(self, request: ProvisionRequest) -> ProvisionedService:
        if request.duration_days < 1 or request.duration_days > 36500:
            raise PanelError("invalid_duration")
        if request.data_limit_gb < 1 or request.data_limit_gb > 1_000_000:
            raise PanelError("invalid_data_limit")
        timeout = aiohttp.ClientTimeout(total=20, connect=8, sock_read=12)
        async with aiohttp.ClientSession(timeout=timeout, headers={"Accept": "application/json"}) as session:
            if self.kind == "pasarguard":
                return await self._provision_pasarguard(session, request)
            if self.kind == "marzban":
                return await self._provision_marzban_compatible(session, request)
            if self.kind == "marzneshin":
                return await self._provision_marzneshin(session, request)
            if self.kind == "3x-ui":
                return await self._provision_3xui(session, request)
            if self.kind == "hiddify":
                return await self._provision_hiddify(session, request)
            if self.kind in {"custom", "rebecca"}:
                return await self._provision_custom(session, request)
        raise PanelError("provider_unsupported")

    async def _provision_marzban_compatible(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        token = await self._admin_token(session)
        headers = {"Authorization": f"Bearer {token}"}
        get_path = str(self.options.get("get_user_path", "/api/user/{username}"))
        existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
        if existing:
            return existing
        payload = {
            "username": request.username,
            "status": "active",
            "expire": _expiry_unix(request),
            "data_limit": request.data_limit_gb * 1024**3,
            "data_limit_reset_strategy": "no_reset",
            "proxies": self.options.get("proxies", {"vless": {}}),
            "inbounds": self.options.get("inbounds", {}),
        }
        path = str(self.options.get("create_user_path", "/api/user"))
        status, body = await self._request(
            session, "POST", path, headers=headers, json_body=payload, allow_statuses=(200, 201, 409)
        )
        if status == 409:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        link = _extract_link(_unwrap(body))
        if not link:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    async def _provision_marzneshin(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        token = await self._admin_token(session, marzneshin=True)
        headers = {"Authorization": f"Bearer {token}"}
        get_path = str(self.options.get("get_user_path", "/api/users/{username}"))
        existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
        if existing:
            return existing
        service_ids = self.options.get("service_ids")
        if not isinstance(service_ids, list) or not service_ids or not all(isinstance(item, int) and item > 0 for item in service_ids):
            raise PanelError("service_ids_missing")
        payload = {
            "username": request.username,
            "service_ids": service_ids,
            "expire_strategy": "fixed_date",
            "expire_date": _expiry_iso(request),
            "data_limit": request.data_limit_gb * 1024**3,
            "data_limit_reset_strategy": "no_reset",
            "note": f"telegram order {request.order_id}",
        }
        path = str(self.options.get("create_user_path", "/api/users"))
        status, body = await self._request(
            session, "POST", path, headers=headers, json_body=payload, allow_statuses=(200, 201, 409)
        )
        if status == 409:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        link = _extract_link(_unwrap(body))
        if not link:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    async def _provision_3xui(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        api_token = str(self.config.get("api_token", ""))
        inbound_ids = self.options.get("inbound_ids")
        if not api_token:
            raise PanelError("credentials_missing")
        if not isinstance(inbound_ids, list) or not inbound_ids or not all(isinstance(item, int) and item > 0 for item in inbound_ids):
            raise PanelError("inbound_ids_missing")
        headers = {"Authorization": f"Bearer {api_token}"}
        encoded_email = quote(request.username, safe="")
        links_path = str(self.options.get("links_path", "/panel/api/clients/links/{email}"))
        links_path = links_path.format(email=encoded_email)
        status, body = await self._request(session, "GET", links_path, headers=headers, allow_statuses=(200, 404))
        if status == 200:
            link = self._link_list(_unwrap(body))
            if link:
                return ProvisionedService(request.username, link)
        elif status != 404:
            raise PanelError(f"http_{status}")

        sub_id = f"o{request.order_id:x}"
        client = {
            "email": request.username,
            "subId": sub_id,
            "totalGB": request.data_limit_gb * 1024**3,
            "expiryTime": _expiry_unix(request) * 1000,
            "enable": True,
            "comment": f"telegram order {request.order_id}",
        }
        create_path = str(self.options.get("create_user_path", "/panel/api/clients/add"))
        status, body = await self._request(
            session,
            "POST",
            create_path,
            headers=headers,
            json_body={"client": client, "inboundIds": inbound_ids},
            allow_statuses=(200, 201, 409),
        )
        if status == 409:
            # A timed-out/retried order may already exist; fetch links again using the stable email.
            status, body = await self._request(session, "GET", links_path, headers=headers, allow_statuses=(200, 404))
            link = self._link_list(_unwrap(body)) if status == 200 else None
            if link:
                return ProvisionedService(request.username, link)
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        if _unwrap(body) is None and isinstance(body, dict) and body.get("success") is False:
            raise PanelError("panel_rejected")
        status, body = await self._request(session, "GET", links_path, headers=headers, allow_statuses=(200,))
        link = self._link_list(_unwrap(body))
        if not link:
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    async def _provision_pasarguard(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        token = await self._admin_token(session)
        headers = {"Authorization": f"Bearer {token}"}
        get_path = str(self.options.get("get_user_path", "/api/user/by-username/{username}"))
        existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
        if existing:
            return existing
        group_ids = self.options.get("group_ids")
        if not isinstance(group_ids, list) or not group_ids or not all(
            isinstance(item, int) and item > 0 for item in group_ids
        ):
            raise PanelError("group_ids_missing")
        payload = {
            "username": request.username,
            "status": "active",
            "expire": _expiry_iso(request),
            "data_limit": request.data_limit_gb * 1024**3,
            "data_limit_reset_strategy": "no_reset",
            "proxy_settings": self.options.get("proxy_settings", {}),
            "group_ids": group_ids,
            "note": f"telegram order {request.order_id}",
        }
        create_path = str(self.options.get("create_user_path", "/api/user"))
        status, body = await self._request(
            session, "POST", create_path, headers=headers, json_body=payload, allow_statuses=(200, 201, 409)
        )
        if status == 409:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        link = _extract_link(_unwrap(body))
        if not link:
            existing = await self._existing_marzban_style(session, token, request, path_template=get_path)
            if existing:
                return existing
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    @staticmethod
    def _link_list(value: Any) -> str | None:
        if isinstance(value, list):
            links = [item.strip() for item in value if isinstance(item, str) and item.strip().startswith((
                "vless://", "vmess://", "trojan://", "ss://", "hysteria://", "hysteria2://", "hy2://", "tuic://"
            ))]
            return "\n".join(links[:20]) if links else None
        if isinstance(value, dict):
            return PanelProvisioner._link_list(value.get("links") or value.get("obj"))
        return None

    async def _provision_hiddify(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        api_key = str(self.config.get("api_key", ""))
        admin_path = str(self.options.get("admin_proxy_path", "")).strip("/")
        if not api_key or not admin_path:
            raise PanelError("credentials_or_admin_path_missing")
        root = f"/{admin_path}/api/v2/admin"
        headers = {"Hiddify-API-Key": api_key}
        create_path = str(self.options.get("create_user_path", root + "/user/"))
        existing = await self._existing_hiddify(session, request, headers, root)
        if existing:
            return existing
        default_payload = {
            "name": request.username,
            "usage_limit_GB": request.data_limit_gb,
            "package_days": request.duration_days,
            "mode": str(self.options.get("mode", "no_reset")),
            "comment": f"telegram order {request.order_id}",
        }
        configured_payload = self.options.get("create_payload")
        payload = (
            self._render_template(configured_payload, {
                "username": request.username,
                "order_id": request.order_id,
                "duration_days": request.duration_days,
                "data_limit_gb": request.data_limit_gb,
                "expires_at": _expiry_iso(request),
            })
            if isinstance(configured_payload, dict)
            else default_payload
        )
        status, body = await self._request(
            session, "POST", create_path, headers=headers, json_body=payload, allow_statuses=(200, 201, 409)
        )
        if status == 409:
            existing = await self._existing_hiddify(session, request, headers, root)
            if existing:
                return existing
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        obj = _unwrap(body)
        link = _extract_link(obj)
        if not link:
            obj_map = _mapping(obj)
            user_id = obj_map.get("uuid") or obj_map.get("id")
            if isinstance(user_id, str):
                get_path = str(self.options.get("get_user_path", root + "/user/{uuid}/")).format(
                    uuid=quote(user_id, safe="")
                )
                status, detail = await self._request(session, "GET", get_path, headers=headers, allow_statuses=(200,))
                if status == 200:
                    link = _extract_link(_unwrap(detail))
        if not link:
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    async def _existing_hiddify(
        self,
        session: aiohttp.ClientSession,
        request: ProvisionRequest,
        headers: dict[str, str],
        root: str,
    ) -> ProvisionedService | None:
        """Find a previously created Hiddify user so retrying cannot duplicate it."""
        find_path = str(self.options.get("find_user_path", root + "/user/"))
        find_path = find_path.format(username=quote(request.username, safe=""))
        status, body = await self._request(session, "GET", find_path, headers=headers, allow_statuses=(200, 404))
        if status == 404:
            return None
        if status != 200:
            raise PanelError(f"http_{status}")
        username_field = str(self.options.get("find_user_name_field", "name"))
        user = self._find_named_record(_unwrap(body), request.username, username_field)
        if user is None:
            return None
        link = _extract_link(user)
        user_id = user.get("uuid") or user.get("id")
        if not link and isinstance(user_id, (str, int)):
            detail_path = str(self.options.get("get_user_path", root + "/user/{uuid}/"))
            detail_path = detail_path.format(uuid=quote(str(user_id), safe=""), username=quote(request.username, safe=""))
            status, detail = await self._request(session, "GET", detail_path, headers=headers, allow_statuses=(200,))
            if status == 200:
                link = _extract_link(_unwrap(detail))
        if not link:
            raise PanelError("existing_user_link_missing")
        return ProvisionedService(request.username, link)

    @staticmethod
    def _find_named_record(value: Any, username: str, name_field: str) -> dict[str, Any] | None:
        if isinstance(value, dict):
            if str(value.get(name_field, "")) == username:
                return value
            for child in value.values():
                found = PanelProvisioner._find_named_record(child, username, name_field)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = PanelProvisioner._find_named_record(child, username, name_field)
                if found:
                    return found
        return None

    async def _provision_custom(
        self, session: aiohttp.ClientSession, request: ProvisionRequest
    ) -> ProvisionedService:
        """A narrow custom JSON connector for panels whose API can be described in config."""
        create_path = self.options.get("create_user_path")
        idempotency_path = self.options.get("get_user_path")
        link_field = str(self.options.get("response_link_field", "subscription_url"))
        configured_headers = self.config.get("headers")
        if not isinstance(create_path, str) or not create_path.startswith("/"):
            raise PanelError("custom_create_path_missing")
        if not isinstance(idempotency_path, str) or not idempotency_path.startswith("/"):
            raise PanelError("custom_get_path_required")
        if not isinstance(configured_headers, dict) or not configured_headers:
            raise PanelError("custom_auth_headers_missing")
        headers = {str(k): str(v) for k, v in configured_headers.items()}
        get_path = idempotency_path.format(username=quote(request.username, safe=""))
        status, body = await self._request(session, "GET", get_path, headers=headers, allow_statuses=(200, 404))
        if status == 200:
            link = self._custom_link(body, link_field)
            if link:
                return ProvisionedService(request.username, link)
        elif status != 404:
            raise PanelError(f"http_{status}")
        template = self.options.get("create_payload")
        if not isinstance(template, dict):
            raise PanelError("custom_payload_missing")
        values = {
            "username": request.username,
            "order_id": request.order_id,
            "duration_days": request.duration_days,
            "data_limit_gb": request.data_limit_gb,
            "expires_at": _expiry_iso(request),
        }
        payload = self._render_template(template, values)
        status, body = await self._request(
            session, "POST", create_path, headers=headers, json_body=payload, allow_statuses=(200, 201, 409)
        )
        if status == 409:
            status, body = await self._request(session, "GET", get_path, headers=headers, allow_statuses=(200, 404))
            link = self._custom_link(body, link_field) if status == 200 else None
            if link:
                return ProvisionedService(request.username, link)
            raise PanelError("username_conflict")
        if status not in {200, 201}:
            raise PanelError("create_failed" if status in {400, 422} else f"http_{status}")
        link = self._custom_link(body, link_field)
        if not link:
            status, body = await self._request(session, "GET", get_path, headers=headers, allow_statuses=(200,))
            link = self._custom_link(body, link_field)
        if not link:
            raise PanelError("created_user_link_missing")
        return ProvisionedService(request.username, link)

    @staticmethod
    def _render_template(value: Any, values: dict[str, Any]) -> Any:
        if isinstance(value, dict):
            return {str(k): PanelProvisioner._render_template(v, values) for k, v in value.items()}
        if isinstance(value, list):
            return [PanelProvisioner._render_template(item, values) for item in value]
        if isinstance(value, str) and value.startswith("{{") and value.endswith("}}"):
            key = value[2:-2].strip()
            if key not in values:
                raise PanelError("custom_template_variable_invalid")
            return values[key]
        return value

    @staticmethod
    def _custom_link(body: Any, field: str) -> str | None:
        current = body
        for part in field.split("."):
            current = _mapping(current).get(part)
        if isinstance(current, str) and current.startswith(("https://", "http://", "vless://", "vmess://", "trojan://", "ss://")):
            return current
        return _extract_link(body)


def provisioner_for(panel_key: str, configs: dict[str, dict[str, Any]]) -> PanelProvisioner:
    config = configs.get(panel_key)
    if config is None:
        raise PanelError("panel_not_configured")
    return PanelProvisioner(panel_key, config)
