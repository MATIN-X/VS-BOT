from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from unittest import mock

import vpnshop.installer as installer

FAKE_BOT_TOKEN = "123456789:" + "X" * 36


class InstallerHttpFlowTests(unittest.TestCase):
    def test_fragment_token_and_same_origin_submission_create_settings_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "main.py").write_text("", encoding="utf-8")
            (project / "requirements.txt").write_text("", encoding="utf-8")
            web_dir = project / "web"
            web_dir.mkdir()
            for name in ("installer.html", "installer.css", "installer.js"):
                shutil.copy2(installer.WEB_DIR / name, web_dir / name)

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            output = io.StringIO()
            environment = {"INSTALLER_BIND_HOST": "127.0.0.1", "INSTALLER_PORT": str(port)}
            thread = threading.Thread(target=installer.run_installer, daemon=True)
            with (
                mock.patch.dict(os.environ, environment, clear=False),
                mock.patch.object(installer, "ROOT", project),
                mock.patch.object(installer, "WEB_DIR", web_dir),
                mock.patch.object(installer, "_TOKEN_TTL_SECONDS", 5),
                contextlib.redirect_stdout(output),
            ):
                thread.start()
                deadline = time.monotonic() + 3
                while "One-time installer link" not in output.getvalue() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertIn("One-time installer link", output.getvalue())
                line = next(line for line in output.getvalue().splitlines() if "One-time installer link" in line)
                link = line.split(": ", 1)[1]
                parts = urlsplit(link)
                token = parts.fragment
                base_url = f"{parts.scheme}://{parts.netloc}"
                with urlopen(base_url + "/", timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("راه‌اندازی فروشگاه VPN".encode(), response.read())

                payload = {
                    "bot_token": FAKE_BOT_TOKEN,
                    "admin_ids": "123456789",
                    "payment_instructions": "کارت به کارت",
                    "panel_configs_json": "{}",
                    "bot_mode": "polling",
                }
                request = Request(
                    base_url + "/install",
                    data=json.dumps(payload, ensure_ascii=False).encode(),
                    headers={"Content-Type": "application/json", "X-Setup-Token": token},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as forbidden:
                    urlopen(request, timeout=2)
                self.assertEqual(forbidden.exception.code, 403)
                forbidden.exception.close()

                request.add_header("Origin", base_url)
                with urlopen(request, timeout=2) as response:
                    self.assertEqual(response.status, 201)
                    result = json.loads(response.read().decode())
                    self.assertTrue(result["ok"])
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
                self.assertTrue((project / ".env").is_file())
                self.assertTrue((project / "data").is_dir())


if __name__ == "__main__":
    unittest.main()
