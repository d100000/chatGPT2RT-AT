"""Bounded email OTP retrieval from an explicitly supplied public HTTP endpoint."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import html
import ipaddress
import json
import logging
import re
import socket
from urllib.parse import urlsplit

import httpx


POLL_TIMEOUT = 30
REQUEST_TIMEOUT = 5
POLL_INTERVAL = 3
MAX_RESPONSE_BYTES = 64 * 1024
_URL_ERROR = "邮箱验证码链接须为有效的公网 HTTP/HTTPS 地址"
_CODE = re.compile(r"[0-9]{6}")
_LABEL = r"(?:\b(?:verification\s+code|security\s+code|one[ -]time\s+(?:code|password)|authentication\s+code|confirmation\s+code|login\s+code|sign[ -]?in\s+code|email\s+code|otp|code)\b|验证码|校验码|动态码)"
_TEXT_CODE = re.compile(_LABEL + r"[^0-9]{0,40}(?<![0-9])([0-9]{6})(?![0-9])", re.I)
_CODE_KEYS = {"code", "otp", "verification_code", "verificationcode", "email_code", "auth_code"}
_CONTENT_KEYS = {"text", "content", "body", "message", "html", "subject"}
_CONTAINER_KEYS = {"data", "result", "email", "mail", "emails", "messages", "items", "payload"}
_PRIVATE_REQUEST = ContextVar("email_code_private_request", default=False)


class _PrivateRequestLogFilter(logging.Filter):
    def filter(self, record):
        # HTTPX logs the complete URL; HTTPcore DEBUG traces include response
        # headers and exceptions. Context-local filtering leaves other tasks alone.
        return not _PRIVATE_REQUEST.get()


for _logger_name in ("httpx", "httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger_name).addFilter(_PrivateRequestLogFilter())


def _public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        return (address.is_global and not address.is_multicast and not address.is_reserved
                and not address.is_loopback and not address.is_link_local
                and not address.is_unspecified and not address.is_private)
    except ValueError:
        return False


def normalize_email_code_url(value: str) -> str:
    """Accept provider export escaping without ever including the value in errors."""
    try:
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError
        value = value.strip()
        value = re.sub(r"^(https?)\\://", r"\1://", value, flags=re.I)
        if value.endswith("\\"):
            value = value[:-1]
        if not value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError
        if "\\" in value or "#" in value:
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port == 0 or parsed.netloc.endswith(":")):
            raise ValueError
        if "%" in parsed.hostname:
            raise ValueError
        hostname = parsed.hostname.rstrip(".").lower()
        if hostname == "localhost" or hostname.endswith(".localhost"):
            raise ValueError
        try:
            ipaddress.ip_address(parsed.hostname)
        except ValueError:
            # The resolver checks domains immediately before network use.
            pass
        else:
            if not _public_address(parsed.hostname):
                raise ValueError
        httpx.URL(value)  # Also validate IDNA and invalid URL code points.
        return value
    except (ValueError, TypeError, httpx.InvalidURL):
        raise ValueError(_URL_ERROR) from None


def _text_codes(value: str) -> set[str]:
    text = html.unescape(re.sub(r"<[^>]*>", " ", value)).strip()
    if _CODE.fullmatch(text):
        return {text}
    # Do not mistake digits in account identifiers or URLs for an OTP.
    text = re.sub(r"https?://\S+|[^\s@]+@[^\s@]+", " ", text, flags=re.I)
    return set(_TEXT_CODE.findall(text))


def extract_email_code(content: str) -> str | None:
    """Return one unambiguous six-digit OTP; ignore unrelated JSON metadata."""
    try:
        document = json.loads(content)
    except (ValueError, RecursionError):
        candidates = _text_codes(content)
    else:
        candidates: set[str] = set()

        def visit(value, depth=0):
            if depth > 8:
                return
            if isinstance(value, str):
                candidates.update(_text_codes(value))
            elif isinstance(value, dict):
                fields = {key.casefold(): item for key, item in value.items()}
                status = fields.get("status")
                if (fields.get("success") is False or status is False
                        or isinstance(status, str) and status.casefold() in {"error", "failed", "failure", "invalid", "not_found"}
                        or fields.get("error") not in (None, False, "", 0)):
                    return
                envelope = bool(fields.keys() & {"data", "message", "msg", "status", "error", "success"})
                for key, item in fields.items():
                    if key in _CODE_KEYS:
                        # Numeric code in a response envelope is commonly a
                        # provider status (including six-digit business errors).
                        if key == "code" and isinstance(item, int) and envelope:
                            continue
                        candidate = str(item).strip() if isinstance(item, (str, int)) else ""
                        if _CODE.fullmatch(candidate):
                            candidates.add(candidate)
                    elif key in _CONTENT_KEYS or key in _CONTAINER_KEYS:
                        visit(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    visit(item, depth + 1)

        if isinstance(document, int) and not isinstance(document, bool) and _CODE.fullmatch(str(document)):
            candidates.add(str(document))
        else:
            visit(document)
    return next(iter(candidates)) if len(candidates) == 1 else None


async def _resolve_public(host: str, port: int) -> str | None:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(record[4][0] for record in records))
    else:
        addresses = [host]
    if not addresses or not all(_public_address(address) for address in addresses):
        return None
    return addresses[0]


async def fetch_email_code(url: str) -> str | None:
    """Poll only this endpoint, returning None for a safe manual-entry fallback."""
    async def poll() -> str | None:
        original = httpx.URL(normalize_email_code_url(url))
        host = original.raw_host.decode("ascii")
        address = await asyncio.wait_for(
            _resolve_public(host, original.port or (443 if original.scheme == "https" else 80)),
            REQUEST_TIMEOUT,
        )
        if address is None:
            return None
        pinned = original.copy_with(host=address)
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            while True:
                async def request() -> str | None:
                    async with client.stream(
                        "GET", pinned,
                        headers={"Host": original.netloc.decode("ascii"), "Accept": "application/json, text/plain, text/html",
                                 "Accept-Encoding": "identity", "Cache-Control": "no-cache"},
                        extensions={"sni_hostname": host},
                    ) as response:
                        if response.status_code not in {200, 204}:
                            raise ValueError("Email endpoint unavailable")
                        if response.headers.get("content-encoding", "").strip().lower() not in {"", "identity"}:
                            # Enforce our identity request before HTTPX can allocate
                            # a decompressed chunk larger than the response limit.
                            raise ValueError("Compressed email response refused")
                        length = response.headers.get("content-length")
                        if length and int(length) > MAX_RESPONSE_BYTES:
                            raise ValueError("Email response too large")
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise ValueError("Email response too large")
                            data.extend(chunk)
                        return extract_email_code(bytes(data).decode("utf-8", errors="replace"))

                code = await asyncio.wait_for(request(), REQUEST_TIMEOUT)
                if code is not None:
                    return code
                await asyncio.sleep(POLL_INTERVAL)

    token = _PRIVATE_REQUEST.set(True)
    try:
        try:
            return await asyncio.wait_for(poll(), POLL_TIMEOUT)
        except (ValueError, OSError, httpx.HTTPError, asyncio.TimeoutError):
            # Never forward an HTTP exception: it can contain the private inbox URL.
            return None
    finally:
        _PRIVATE_REQUEST.reset(token)
