"""Proxy input contracts; only synthetic credentials and injected network work."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote, urlsplit

from rt_extractor.api import _normalize_proxy, extract_tokens
from rt_extractor.batch_cli import parse_grouped_accounts
from tests.test_api import response
from tests.test_batch import bundle, record
from tests.web_client import browser_headers
from rt_extractor.web import create_app as create_test_app


HOST = "192.0.2.10"
USER = "synthetic-proxy-user"
PASSWORD = "synthetic-proxy-password"
SHORT_PROXY = f"{HOST}:7298:{USER}:{PASSWORD}"
URL_PROXY = f"http://{USER}:{PASSWORD}@{HOST}:7298"


class ProxyNormalizationTests(unittest.TestCase):
    def test_short_formats_default_to_http(self):
        cases = {
            SHORT_PROXY: URL_PROXY,
            f"  {SHORT_PROXY}  ": URL_PROXY,
            f"{HOST}:7298": f"http://{HOST}:7298",
            "proxy.example:8080:user:pass": "http://user:pass@proxy.example:8080",
            "[2001:db8::10]:7298:user:pass": "http://user:pass@[2001:db8::10]:7298",
            "[2001:db8::10]:7298": "http://[2001:db8::10]:7298",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(_normalize_proxy(source), expected)

    def test_credentials_are_encoded_without_losing_reserved_characters(self):
        username = "user@/?#%+姓名"
        password = "pass://word:@/?#%40+密 码"
        normalized = _normalize_proxy(f"{HOST}:7298:{username}:{password}")
        parsed = urlsplit(normalized)
        self.assertEqual(parsed.hostname, HOST)
        self.assertEqual(parsed.port, 7298)
        self.assertEqual(unquote(parsed.username), username)
        self.assertEqual(unquote(parsed.password), password)
        self.assertEqual(parsed.path, "")
        self.assertEqual(parsed.query, "")
        self.assertEqual(parsed.fragment, "")
        self.assertIn("%2540", normalized)
        self.assertEqual(_normalize_proxy(normalized), normalized)

    def test_standard_urls_and_encoded_credentials_are_preserved(self):
        for scheme in ("http", "https", "socks5", "socks5h"):
            for address in ("127.0.0.1:7890", "user%40name:pass%3Aword@proxy.example:1080/", "[2001:db8::10]:1080"):
                value = f"{scheme}://{address}"
                with self.subTest(scheme=scheme, address=address):
                    self.assertEqual(_normalize_proxy(value), value)
                    self.assertEqual(_normalize_proxy(f"  {value}  "), value)

    def test_empty_proxy_means_direct_connection(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertIsNone(_normalize_proxy(value))

    def test_invalid_inputs_raise_safe_errors(self):
        values = [
            42, True, {}, [], "proxy.example", "proxy.example:bad:user:pass",
            "proxy.example:0:user:pass", "proxy.example:65536:user:pass",
            "proxy.example:7298:user", "proxy.example:7298::pass", "proxy.example:7298:user:",
            ":7298:user:pass", "2001:db8::10:7298:user:pass", "[broken]:7298:user:pass",
            "ftp://proxy.example:21", "http://proxy.example:bad", "http://proxy.example:65536",
            "http://proxy.example:80/path", "http://proxy.example:80?query", "http://proxy.example:80#fragment",
            f"{HOST}:bad:{USER}:{PASSWORD}",
            f"{HOST}:7298:{USER}:pass\nword", f"{HOST}:7298:us\ter:pass",
            "http://proxy.exa\rmple:80", f"{HOST}:7298:{USER}:pass\x00word",
        ]
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                _normalize_proxy(value)
            self.assertNotIn(USER, str(caught.exception))
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_grouped_cli_uses_normalized_proxy(self):
        groups = parse_grouped_accounts(record("one@example.com") + "\n" + record("two@example.com"), proxy=SHORT_PROXY)
        self.assertEqual([credentials["proxy"] for group in groups for _, credentials in group], [URL_PROXY, URL_PROXY])


class ProxyApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_api_passes_normalized_proxy_to_login(self):
        with patch("rt_extractor._protocol.login.login_get_tokens", new=AsyncMock(return_value=response())) as login:
            await extract_tokens("synthetic@example.com", "synthetic-account-password", proxy=SHORT_PROXY)
        self.assertEqual(login.await_args.kwargs["proxy"], URL_PROXY)

    async def test_invalid_proxy_never_reaches_login(self):
        with patch("rt_extractor._protocol.login.login_get_tokens", new=AsyncMock()) as login:
            with self.assertRaises(ValueError) as caught:
                await extract_tokens("synthetic@example.com", "synthetic-account-password", proxy=f"{HOST}:bad:{USER}:{PASSWORD}")
        login.assert_not_awaited()
        self.assertNotIn(USER, str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))


class ProxyWebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.calls = []

        async def extract(email, password, **kwargs):
            self.calls.append(kwargs)
            return bundle(email)

        self.app = create_test_app(output_dir=Path(self.temporary.name), extractor=extract)
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        self.headers = browser_headers(self.app, self.client)

    def wait_for(self, path, terminal):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = self.client.get(path, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            payload = payload.get("job", payload)
            if payload["status"] in terminal:
                return payload
            time.sleep(.01)
        self.fail("Synthetic proxy test did not finish")

    def assert_proxy_private(self, payload):
        text = json.dumps(payload)
        for value in (USER, PASSWORD, SHORT_PROXY, URL_PROXY):
            self.assertNotIn(value, text)

    def test_single_job_accepts_short_proxy(self):
        response = self.client.post("/api/jobs", json={
            "email": "one@example.com", "password": "synthetic-account-password", "proxy": SHORT_PROXY,
        }, headers=self.headers)
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        job = response.get_json()
        job = job.get("job", job)
        done = self.wait_for(f"/api/jobs/{job['id']}", {"success", "error", "cancelled"})
        self.assertEqual(done["status"], "success")
        self.assertEqual(self.calls[0]["proxy"], URL_PROXY)
        self.assert_proxy_private(job)
        self.assert_proxy_private(done)

    def test_batch_applies_normalized_proxy_to_every_account(self):
        response = self.client.post("/api/batches", json={
            "accounts_text": record("one@example.com") + "\n" + record("two@example.com"),
            "proxy": SHORT_PROXY, "concurrency": 1,
        }, headers=self.headers)
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        batch = response.get_json()
        done = self.wait_for(f"/api/batches/{batch['id']}", {"completed", "cancelled"})
        self.assertEqual(done["counts"]["success"], 2)
        self.assertEqual([call["proxy"] for call in self.calls], [URL_PROXY, URL_PROXY])
        self.assert_proxy_private(batch)
        self.assert_proxy_private(done)

    def test_invalid_short_proxy_is_rejected_without_exposing_credentials(self):
        response = self.client.post("/api/batches", json={
            "accounts_text": record("one@example.com") + "\n" + record("two@example.com"),
            "proxy": f"{HOST}:bad:{USER}:{PASSWORD}",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        self.assert_proxy_private(response.get_json())
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
