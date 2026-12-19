from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from vpnshop.web_auth import validate_miniapp_init_data, validate_telegram_login


BOT_TOKEN = "123456789:example_token_for_tests_only"
NOW = 1_800_000_000


def signed_init_data(fields: dict[str, str]) -> str:
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields = dict(fields)
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def signed_login(fields: dict[str, str]) -> dict[str, str]:
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hashlib.sha256(BOT_TOKEN.encode()).digest()
    fields = dict(fields)
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return fields


class TelegramWebAuthTests(unittest.TestCase):
    def test_valid_miniapp_data_returns_signed_user(self) -> None:
        fields = {
            "auth_date": str(NOW),
            "query_id": "query-test",
            "user": json.dumps({"id": 12345, "username": "buyer"}, separators=(",", ":")),
        }
        self.assertEqual(validate_miniapp_init_data(signed_init_data(fields), BOT_TOKEN, now=NOW), {
            "id": 12345, "username": "buyer",
        })

    def test_modified_or_replayed_miniapp_data_is_rejected(self) -> None:
        fields = {"auth_date": str(NOW), "user": json.dumps({"id": 7})}
        raw = signed_init_data(fields)
        self.assertIsNone(validate_miniapp_init_data(raw + "&user=%7B%22id%22%3A8%7D", BOT_TOKEN, now=NOW))
        stale = signed_init_data({"auth_date": str(NOW - 301), "user": json.dumps({"id": 7})})
        self.assertIsNone(validate_miniapp_init_data(stale, BOT_TOKEN, now=NOW))

    def test_duplicate_fields_and_unsigned_identity_are_rejected(self) -> None:
        signed = signed_init_data({"auth_date": str(NOW), "user": json.dumps({"id": 7})})
        self.assertIsNone(validate_miniapp_init_data(signed + "&auth_date=" + str(NOW), BOT_TOKEN, now=NOW))
        self.assertIsNone(validate_miniapp_init_data("auth_date=1800000000&user=%7B%22id%22%3A7%7D", BOT_TOKEN, now=NOW))

    def test_valid_login_widget_payload_is_checked(self) -> None:
        payload = signed_login({"auth_date": str(NOW), "id": "2468", "username": "buyer"})
        self.assertEqual(validate_telegram_login(payload, BOT_TOKEN, now=NOW), {"id": 2468, "username": "buyer"})
        payload["username"] = "attacker"
        self.assertIsNone(validate_telegram_login(payload, BOT_TOKEN, now=NOW))

    def test_login_widget_rejects_stale_or_invalid_identity(self) -> None:
        stale = signed_login({"auth_date": str(NOW - 901), "id": "2468"})
        self.assertIsNone(validate_telegram_login(stale, BOT_TOKEN, now=NOW))
        invalid_id = signed_login({"auth_date": str(NOW), "id": "0"})
        self.assertIsNone(validate_telegram_login(invalid_id, BOT_TOKEN, now=NOW))


if __name__ == "__main__":
    unittest.main()
