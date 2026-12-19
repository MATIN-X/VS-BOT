from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from vpnshop.installer import SetupError, _read_config, _same_origin, _write_environment

FAKE_BOT_TOKEN = "123456789:" + "X" * 36


def minimal_config(**updates: object) -> dict[str, object]:
    result: dict[str, object] = {
        "bot_token": FAKE_BOT_TOKEN,
        "admin_ids": "123456789",
        "payment_instructions": "کارت به کارت",
        "panel_configs_json": "{}",
        "bot_mode": "polling",
    }
    result.update(updates)
    return result


class InstallerConfigTests(unittest.TestCase):
    def test_builds_private_config_and_generates_encryption_key(self) -> None:
        values = _read_config(minimal_config(payment_instructions="خط اول\nخط دوم"))
        self.assertRegex(values["ENCRYPTION_KEY"], r"^[A-Za-z0-9_-]{43}=$")
        self.assertEqual(values["ADMIN_IDS"], "123456789")
        self.assertEqual(values["PAYMENT_INSTRUCTIONS"], "خط اول\nخط دوم")
        self.assertEqual(values["WEB_BIND_HOST"], "127.0.0.1")
        self.assertNotIn("WEBHOOK_PUBLIC_URL", values)

    def test_rejects_mismatched_bale_credentials(self) -> None:
        with self.assertRaises(SetupError):
            _read_config(minimal_config(bale_bot_token=FAKE_BOT_TOKEN))

    def test_rejects_incomplete_channel_gate(self) -> None:
        with self.assertRaises(SetupError):
            _read_config(minimal_config(required_channel_id="@vpn_shop"))

    def test_rejects_invalid_url_ports_and_oversized_ids(self) -> None:
        with self.assertRaises(SetupError):
            _read_config(minimal_config(mini_app_url="https://shop.example.test:99999/miniapp"))
        with self.assertRaises(SetupError):
            _read_config(minimal_config(admin_ids="9" * 100))

    def test_accepts_rebecca_rest_configuration_as_json(self) -> None:
        panel = {
            "rebecca": {
                "type": "rebecca",
                "base_url": "https://panel.example.test",
                "headers": {"Authorization": "Bearer example"},
                "options": {
                    "create_user_path": "/api/users",
                    "get_user_path": "/api/users/by-name/{username}",
                    "response_link_field": "subscription_url",
                    "create_payload": {"username": "{{username}}"},
                },
            }
        }
        values = _read_config(minimal_config(panel_configs_json=json.dumps(panel)))
        self.assertEqual(json.loads(values["PANEL_CONFIGS_JSON"]), panel)

    def test_rejects_http_webhook_public_url(self) -> None:
        with self.assertRaises(SetupError):
            _read_config(minimal_config(
                bot_mode="webhook",
                webhook_public_url="http://bot.example.test:8443",
            ))
        with self.assertRaises(SetupError):
            _read_config(minimal_config(
                bot_mode="webhook",
                webhook_public_url="https://bot.example.test:0",
            ))

    def test_webhook_defaults_to_loopback_and_rejects_public_plaintext_listener(self) -> None:
        values = _read_config(minimal_config(
            bot_mode="webhook",
            webhook_public_url="https://bot.example.test:8443",
        ))
        self.assertEqual(values["WEBHOOK_BIND_HOST"], "127.0.0.1")
        self.assertEqual(values["WEBHOOK_BIND_PORT"], "18081")
        with self.assertRaises(SetupError):
            _read_config(minimal_config(
                bot_mode="webhook",
                webhook_public_url="https://bot.example.test:8443",
                webhook_bind_host="0.0.0.0",
                webhook_bind_port="8443",
            ))

    def test_origin_check_requires_the_configured_https_origin(self) -> None:
        base = "https://bot.example.test:8443"
        self.assertTrue(_same_origin(base, "bot.example.test:8443", base))
        self.assertFalse(_same_origin("https://attacker.example", "bot.example.test:8443", base))
        self.assertFalse(_same_origin("https://bot.example.test", "bot.example.test:8443", base))
        self.assertFalse(_same_origin("", "bot.example.test:8443", base))

    def test_environment_writer_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "main.py").write_text("", encoding="utf-8")
            (project / "requirements.txt").write_text("", encoding="utf-8")
            values = _read_config(minimal_config())
            _write_environment(project, values)
            content = (project / ".env").read_text(encoding="utf-8")
            encoded = next(line.split("=", 1)[1] for line in content.splitlines() if line.startswith("PAYMENT_INSTRUCTIONS="))
            self.assertEqual(json.loads(encoded), "کارت به کارت")
            if os.name == "posix":
                self.assertEqual((project / ".env").stat().st_mode & 0o777, 0o600)
                self.assertEqual((project / "data").stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                _write_environment(project, values)


if __name__ == "__main__":
    unittest.main()
