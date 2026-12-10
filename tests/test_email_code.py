"""Email OTP retrieval contracts using only synthetic responses and DNS records."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from rt_extractor.email_code import extract_email_code, fetch_email_code, normalize_email_code_url


URL = "https://codes.example:8443/getcode?id=synthetic@example.com"
ADDRESS = "93.184.216.34"
REAL_CLIENT = httpx.AsyncClient


class EmailCodeParsingTests(unittest.TestCase):
    def test_export_url_escaping_and_custom_ports(self):
        for value, expected in (
            (URL, URL),
            (r" http\://codes.example:28017/getcode?id=synthetic@example.com\ ",
             "http://codes.example:28017/getcode?id=synthetic@example.com"),
            ("https://codes.example/getcode\\", "https://codes.example/getcode"),
            ("http://8.8.8.8:8080/getcode", "http://8.8.8.8:8080/getcode"),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_email_code_url(value), expected)

    def test_bad_urls_raise_only_safe_errors(self):
        values = [None, 42, "", "plain-text", "ftp://codes.example/getcode", "https:///getcode",
                  "http://user:private@codes.example/getcode", "http://@codes.example",
                  "https://codes.example:bad", "https://codes.example:0", "https://codes.example:65536",
                  "http://codes.example:", "http://codes.example/getcode#private",
                  "http://codes.example/#", "http://codes.example/get code", "http://codes.example/ge\ntcode",
                  "http://codes.example/\\\\", "http://127.0.0.1", "http://169.254.169.254",
                  "http://localhost/getcode", "http://LOCALHOST./getcode", "http://api.localhost/getcode",
                  "http://10.0.0.1", "http://100.64.0.1", "http://[::1]", "http://[ff02::1]",
                  "http://[::ffff:127.0.0.1]", "https://codes.example/" + "x" * 2048]
        for value in values:
            with self.subTest(kind=type(value).__name__), self.assertRaises(ValueError) as error:
                normalize_email_code_url(value)
            self.assertEqual(str(error.exception), "邮箱验证码链接须为有效的公网 HTTP/HTTPS 地址")

    def test_plain_json_and_mail_codes(self):
        cases = {
            "012345": "012345",
            '"012345"': "012345",
            "123456": "123456",
            '{"code":200,"data":{"code":"012345"}}': "012345",
            '{"status":200,"data":{"otp":123456}}': "123456",
            '{"data":"012345"}': "012345",
            '{"data":{"verification_code":"012345"}}': "012345",
            '{"data":{"message":"Your verification code is 012345."}}': "012345",
            "您的验证码是：012345，请勿泄露。": "012345",
            "<p>Your verification code is <b>012345</b>.</p>": "012345",
            '{"code":"012345", "message":"OTP: 012345"}': "012345",
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                self.assertEqual(extract_email_code(content), expected)

    def test_metadata_missing_and_ambiguous_codes_are_ignored(self):
        for content in (
            "", "waiting for mail", "postcode: 123456", "id=123456 at 2026-12-10",
            '{"code":200,"data":null,"id":"123456","timestamp":123456}',
            '{"status":123456,"data":{"id":"012345"}}',
            '{"code":100001,"message":"mailbox not found","data":null}',
            '{"success":false,"data":{"code":"012345"}}',
            '{"status":"error","code":"012345"}',
            '{"error":"mailbox not found","data":{"otp":"012345"}}',
            '{"data":[{"otp":"012345"},{"otp":"123456"}]}',
            "Your code is 012345. Previous code is 123456.",
            "verification code: https://codes.example/get?id=123456",
            "code: synthetic-123456@example.com", "code: 1234567", "code: 12345",
        ):
            with self.subTest(content=content):
                self.assertIsNone(extract_email_code(content))


class EmailCodeFetchTests(unittest.IsolatedAsyncioTestCase):
    def client_patch(self, handler, options=None):
        def factory(**kwargs):
            if options is not None:
                options.update(kwargs)
            return REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)
        return patch("rt_extractor.email_code.httpx.AsyncClient", side_effect=factory)

    async def test_pins_public_address_and_preserves_host_sni_and_query(self):
        requests, options = [], {}

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"code": 200, "data": {"code": "012345"}})

        with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler, options):
            self.assertEqual(await fetch_email_code(URL), "012345")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.host, ADDRESS)
        self.assertEqual(requests[0].url.scheme, "https")
        self.assertEqual(requests[0].url.query, b"id=synthetic@example.com")
        self.assertEqual(requests[0].headers["host"], "codes.example:8443")
        self.assertEqual(requests[0].extensions["sni_hostname"], "codes.example")
        self.assertFalse(options["trust_env"])
        self.assertFalse(options["follow_redirects"])
        self.assertNotEqual(options.get("verify"), False)

    async def test_dns_with_any_non_public_address_never_connects(self):
        loop = asyncio.get_running_loop()
        for addresses in (["127.0.0.1"], [ADDRESS, "10.0.0.1"], ["169.254.169.254"], ["ff02::1"]):
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]
            with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=records)), patch("rt_extractor.email_code.httpx.AsyncClient") as client:
                self.assertIsNone(await fetch_email_code(URL))
                client.assert_not_called()

    async def test_public_dns_is_resolved_once_before_polling(self):
        loop = asyncio.get_running_loop()
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ADDRESS, 8443))]
        calls = []

        def handler(request):
            calls.append(request.url.host)
            return httpx.Response(200, json={"data": "012345" if len(calls) == 2 else "waiting"})

        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=records)) as resolver, self.client_patch(handler), patch("rt_extractor.email_code.POLL_INTERVAL", 0):
            self.assertEqual(await fetch_email_code(URL), "012345")
        resolver.assert_awaited_once()
        self.assertEqual(calls, [ADDRESS, ADDRESS])

    async def test_redirect_is_not_followed(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})

        with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler):
            self.assertIsNone(await fetch_email_code(URL))
        self.assertEqual(len(requests), 1)

    async def test_httpx_logs_never_include_private_inbox_url(self):
        def handler(request):
            return httpx.Response(200, text="012345")
        logger = logging.getLogger("httpx")
        with self.assertLogs("httpx", level="INFO") as records:
            with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler):
                self.assertEqual(await fetch_email_code(URL), "012345")
            logger.info("unrelated request still logged")
        self.assertEqual(records.output, ["INFO:httpx:unrelated request still logged"])

    async def test_httpcore_debug_headers_and_failures_are_private(self):
        def handler(request):
            logging.getLogger("httpcore.http11").debug("receive_response_headers.complete %s", {"Set-Cookie": "private-session", "Location": URL})
            logging.getLogger("httpcore.connection").debug("connect_tcp.failed %s", URL)
            return httpx.Response(200, text="012345")
        with self.assertLogs("httpcore", level="DEBUG") as records:
            with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler):
                self.assertEqual(await fetch_email_code(URL), "012345")
            logging.getLogger("httpcore.http11").debug("unrelated headers still logged")
            logging.getLogger("httpcore.connection").debug("unrelated connection still logged")
        self.assertEqual(records.output, ["DEBUG:httpcore.http11:unrelated headers still logged", "DEBUG:httpcore.connection:unrelated connection still logged"])

    async def test_oversized_content_is_rejected(self):
        for declared in (False, True):
            def handler(request):
                return httpx.Response(200, content=b"x" * 65537, headers={"content-length": "65537"} if declared else {})
            with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler):
                self.assertIsNone(await fetch_email_code(URL))

    async def test_compressed_responses_are_closed_before_reading_or_decoding(self):
        class UnreadStream(httpx.AsyncByteStream):
            read = False
            closed = False

            async def __aiter__(self):
                self.read = True
                yield b"must never be read or decompressed"

            async def aclose(self):
                self.closed = True

        for encoding in ("gzip", "br", "deflate", "GZip", "identity, gzip"):
            stream = UnreadStream()
            def handler(request):
                self.assertEqual(request.headers["accept-encoding"], "identity")
                return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)
            with self.subTest(encoding=encoding), patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler), patch.object(httpx.Response, "aiter_bytes") as decoded:
                self.assertIsNone(await fetch_email_code(URL))
                decoded.assert_not_called()
            self.assertFalse(stream.read)
            self.assertTrue(stream.closed)

    async def test_explicit_identity_encoding_remains_supported(self):
        class IdentityStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"012345"

        def handler(request):
            return httpx.Response(200, headers={"Content-Encoding": "identity"}, stream=IdentityStream())
        with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler):
            self.assertEqual(await fetch_email_code(URL), "012345")

    async def test_polling_and_request_timeouts_return_none(self):
        async def pending(request):
            return httpx.Response(200, json={"status": "pending"})
        async def slow(request):
            await asyncio.Event().wait()
        for handler in (pending, slow):
            with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(handler), patch("rt_extractor.email_code.POLL_TIMEOUT", .03), patch("rt_extractor.email_code.REQUEST_TIMEOUT", .02):
                self.assertIsNone(await fetch_email_code(URL))

    async def test_errors_do_not_escape_and_cancellation_propagates(self):
        def failure(request):
            raise httpx.ConnectError("private URL " + URL)
        with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(failure):
            self.assertIsNone(await fetch_email_code(URL))

        entered = asyncio.Event()
        async def hanging(request):
            entered.set()
            await asyncio.Event().wait()
        with patch("rt_extractor.email_code._resolve_public", new=AsyncMock(return_value=ADDRESS)), self.client_patch(hanging):
            task = asyncio.create_task(fetch_email_code(URL))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()
