"""Shared, bounded HTTP transport and event recovery for the local daemon."""

import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import aiohttp

LOCAL_BRIDGE = "http://127.0.0.1:6174"
JSON_LIMIT = 16 * 1024 * 1024
PAGE_SIZE = 100
IMAGE_MAX_BYTES = 26214383  # bridge mediaSendMaxBytes.image
FILE_MAX_BYTES = 50 * 1024 * 1024


class BridgeHTTPError(RuntimeError):
    def __init__(self, status, code=None, reason=None):
        self.status = status
        self.code = code
        self.reason = reason
        detail = " ".join(x for x in (code, reason) if x)
        super().__init__(f"WeChat bridge HTTP {status} {detail}".rstrip())


def account_prefix(account):
    return "/v1/accounts/" + quote(str(account), safe="")


def modern_bridge(status):
    identity = status.get("version") or {}
    if identity.get("apiVersion", 1) != 1:
        raise RuntimeError("Unsupported agent-wechat HTTP API version")
    match = re.match(r"v?(\d+)\.", str(identity.get("version", "")))
    if not match:
        raise RuntimeError("Unknown agent-wechat version")
    return int(match[1]) >= 4


def private_peer(info):
    classification = info.get("classification") or {}
    return (
        info.get("kind") == "direct"
        and classification.get("category") in (None, "unknown")
        and classification.get("namespace") in (None, "wechat")
    )


async def read_bytes(response, limit):
    chunks = []
    size = 0
    async for chunk in response.content.iter_chunked(65536):
        size += len(chunk)
        if size > limit:
            raise ValueError("WeChat response is too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def request_local(client, method, path, *, raw=False, **kwargs):
    async with client.request(
        method, LOCAL_BRIDGE + path, allow_redirects=False, **kwargs
    ) as response:
        if not 200 <= response.status < 300:
            code = reason = None
            try:
                error = json.loads(await read_bytes(response, 65536))["error"]
                for key in ("code", "reason"):
                    value = error.get(key)
                    if isinstance(value, str) and re.fullmatch(
                        r"[a-z0-9_]{1,80}", value
                    ):
                        if key == "code":
                            code = value
                        else:
                            reason = value
            except (ValueError, AttributeError, TypeError, KeyError):
                pass
            raise BridgeHTTPError(response.status, code, reason)
        data = await read_bytes(response, JSON_LIMIT)
        if raw:
            return data, response.headers.get("content-type", "")
        result = json.loads(data) if data else {}
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object from agent-wechat")
        return result


async def account_get(platform, path, *, timeout):
    if platform.get("server_url", "").rstrip("/") != LOCAL_BRIDGE:
        raise ValueError("Expected the local WeChat bridge")
    token = Path(platform["token_file"]).read_text().strip()
    async with aiohttp.ClientSession(
        headers={"Authorization": f"Bearer {token}"},
        trust_env=False,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as client:
        return await request_local(
            client, "GET", account_prefix(platform["account_id"]) + path
        )


def cursor_number(value):
    if not isinstance(value, (int, str)) or not re.fullmatch(
        r"[0-9]{1,20}", str(value)
    ):
        raise ValueError("Invalid WeChat event cursor")
    return int(value)


async def recent_page(request, cursor, cutoff):
    """Find the earliest retained page in the time window without replaying history."""
    page = await request("GET", f"/events?newest=true&limit={PAGE_SIZE}")
    items = page["items"]
    if len(items) < PAGE_SIZE or datetime.fromisoformat(items[0]["createdAt"]) < cutoff:
        return page
    # A busy group can fill an entire page during startup. Search monotonically
    # increasing decimal cursors, treating expired positions as too old.
    low = cursor_number(cursor)
    high = cursor_number(items[0]["cursor"]) - 1
    while low < high:
        mid = (low + high) // 2
        try:
            probe = await request("GET", f"/events?after={mid}&limit=1")
            first = probe["items"]
            if first and datetime.fromisoformat(first[0]["createdAt"]) >= cutoff:
                high = mid
                continue
        except BridgeHTTPError as exc:
            if exc.code != "event_cursor_expired":
                raise
        low = mid + 1
    return await request("GET", f"/events?after={low}&limit={PAGE_SIZE}")


class BridgeAccount:
    """One bridge account: its HTTP session, API generation and own WeChat ID."""

    def __init__(self, account_id):
        self.id = account_id
        self.prefix = account_prefix(account_id)
        self.own_id = ""
        self.http = None
        self.modern = False
        self.version_checked_at = None

    def open(self, token):
        self.http = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=30),
            trust_env=False,
        )

    async def close(self):
        if self.http and not self.http.closed:
            await self.http.close()

    async def request(self, method, path, **kwargs):
        target = path if path == "/v1/status" else self.prefix + path
        return await request_local(self.http, method, target, **kwargs)

    async def check_version(self):
        """Detect the bridge generation once a minute; return whether it changed."""
        now = time.monotonic()
        if self.version_checked_at is not None and now - self.version_checked_at < 60:
            return False
        modern = modern_bridge(await self.request("GET", "/v1/status"))
        changed = modern != self.modern
        self.modern = modern
        self.version_checked_at = now
        return changed

    async def request_bytes(self, path, limit):
        """Read a whole response body (a single read() may return only part)."""
        async with self.http.get(
            LOCAL_BRIDGE + self.prefix + path, allow_redirects=False
        ) as response:
            if response.status != 200:
                raise BridgeHTTPError(response.status)
            data = await read_bytes(response, limit)
        if not data:
            raise ValueError("WeChat media is empty")
        return data
