# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Outgoing text, images and files, each submitted once and confirmed."""

import asyncio
import mimetypes
import re
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import aiohttp
from astrbot.api.platform import MessageType

from .bridge_client import FILE_MAX_BYTES, IMAGE_MAX_BYTES
from .runtime import note_sent
from .text import clean_markdown, image_mime, safe_filename, utf16_len

MEDIA_SUCCESS_STATES = {"accepted", "completed", "succeeded"}
MEDIA_TERMINAL_STATES = MEDIA_SUCCESS_STATES | {
    "available",
    "unsupported",
    "failed",
    "partial",
    "cancelled",
    "expired",
    "needs_review",
}
MENTION_SEPARATOR = "\u2005"  # WeChat mention terminator (four-per-em space)


class MessageSender:
    def __init__(self, account, policy, names, config):
        self.account = account
        self.policy = policy
        self.names = names
        self.platform_id = config.get("id", "")
        self.send_images = bool(config.get("send_images", True))
        self.mention_sender = bool(config.get("mention_sender", False))
        self.strip_markdown = bool(config.get("strip_markdown", True))

    def mention_for(self, source):
        """Build a mention of the asker, or None when disabled, private or unsafe."""
        if (
            not self.mention_sender
            or not source.sender
            or source.type == MessageType.FRIEND_MESSAGE
        ):
            return None
        user_id = source.sender.user_id
        label = (
            getattr(source, "wechat_sender_name", None)
            or source.sender.nickname
            or user_id
            or ""
        )
        return self.make_mention(user_id, label)

    def make_mention(self, user_id, label):
        """Validate a mention target and label as the bridge requires them."""
        label = (label or user_id or "").strip()
        if (
            not user_id
            or user_id == self.account.own_id
            or not re.fullmatch(r"[A-Za-z0-9_@.-]{1,256}", user_id)
            or user_id == "notify@all"
            or not label
            or len(label.encode()) > 1024
            or re.search(r"[\u0000-\u001f\u007f-\u009f\u2005]", label)
        ):
            return None
        return {"userId": user_id, "label": label}

    async def compose_text(self, group, tokens, labels=None):
        """Build a bridge text body from ("plain"|"at", value) tokens.

        Mentions become "@label" + U+2005 with UTF-16 positions; unusable
        targets fall back to plain "@label" text. Returns None when empty.
        """
        labels = dict(labels or {})
        text, ids, positions = "", [], []
        for kind, value in tokens:
            if kind == "plain":
                text += (
                    clean_markdown(value, strip=False) if self.strip_markdown else value
                )
                continue
            label = labels.get(value)
            if not label:
                label = await self.names.member_name(group, value)
            mention = self.make_mention(value, label)
            if not mention:
                text += f"@{(label or value).strip()} "
                continue
            if value not in ids:
                ids.append(value)
            span = f"@{mention['label']}{MENTION_SEPARATOR}"
            start = utf16_len(text)
            text += span
            positions.append(
                {
                    "start": start,
                    "end": start + utf16_len(span),
                    "index": ids.index(value),
                }
            )
        # Trim ordinary whitespace only; a trailing U+2005 ends a mention.
        trimmed = text.lstrip(" \t\r\n")
        shift = utf16_len(text) - utf16_len(trimmed)
        text = trimmed.rstrip(" \t\r\n")
        if not text.strip():
            return None
        if not ids:
            return {"threadId": group, "text": text}
        for position in positions:
            position["start"] -= shift
            position["end"] -= shift
        return {
            "kind": "text",
            "threadId": group,
            "text": text,
            "mentions": {"userIds": ids, "positions": positions},
        }

    async def submit_send(self, body, key):
        """Submit once. A timed-out send may have reached the daemon."""
        try:
            return await self.account.request(
                "POST", "/sends", headers={"Idempotency-Key": key}, json=body
            )
        except (TimeoutError, aiohttp.ClientConnectionError):
            if not self.account.modern:
                raise
            try:
                return await self.account.request(
                    "GET", "/sends/by-idempotency-key?" + urlencode({"key": key})
                )
            except (RuntimeError, TimeoutError, ValueError, aiohttp.ClientError) as exc:
                raise RuntimeError(
                    "WeChat delivery is unconfirmed; do not automatically resend"
                ) from exc

    async def send_segment(self, thread, kind, value, key, mention=None):
        """Send one part from outgoing_segments(); only text can @ someone."""
        if kind == "text":
            await self.send_text(thread, value, key, mention)
        elif kind == "image":
            await self.send_image(thread, value, key)
        else:
            await self.send_file(thread, value, key)

    async def send_text(self, group, text, key, mention=None):
        """Send text (a str or token list); `mention` @s that user first.

        `group` is the thread: an allowed group or a verified private chat,
        where @-mentions do not exist and are dropped.
        """
        if not self.policy.thread_permitted(group):
            raise ValueError("Reply target is not approved")
        tokens = [("plain", text)] if isinstance(text, str) else list(text)
        if group not in self.policy.allowed_groups:
            tokens = [token for token in tokens if token[0] == "plain"]
            mention = None
        labels = {}
        if mention:
            labels[mention["userId"]] = mention["label"]
            if ("at", mention["userId"]) not in tokens:
                tokens.insert(0, ("at", mention["userId"]))
        body = await self.compose_text(group, tokens, labels)
        if not body:
            return
        intent = await self.submit_send(body, key)
        deadline = time.monotonic() + 65
        while (
            intent["state"] in ("queued", "submitting") and time.monotonic() < deadline
        ):
            await asyncio.sleep(1)
            intent = await self.account.request(
                "GET", "/sends/" + quote(intent["id"], safe="")
            )
        if (
            intent.get("accountId", None if self.account.modern else self.account.id)
            != self.account.id
            or intent.get("destination", None if self.account.modern else group)
            != group
        ):
            raise RuntimeError("WeChat send receipt identity mismatch")
        if intent["state"] not in ("accepted", "sent", "server_accepted"):
            raise RuntimeError(
                "WeChat delivery is unconfirmed; do not automatically resend"
            )
        note_sent(self.platform_id)

    async def send_image(self, group, image, key):
        """Upload one image to the bridge and send it to an allowed thread."""
        await self.send_media(group, image, key, "image")

    async def send_file(self, group, file, key):
        """Upload a File component while preserving its display name."""
        await self.send_media(group, file, key, "file")

    async def send_media(self, group, component, key, kind):
        """Send an attachment once and verify the account-scoped media job."""
        if not self.policy.thread_permitted(group):
            raise ValueError("Reply target is not approved")
        if kind == "file":
            file_path = await component.get_file()
            if not file_path:
                raise ValueError("WeChat outgoing file is unavailable")
            path = Path(file_path)
            filename = safe_filename(component.name or path.name)
            mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            limit = FILE_MAX_BYTES
        else:
            path = Path(await component.convert_to_file_path())
            limit = IMAGE_MAX_BYTES
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError(f"WeChat {kind} is empty or larger than {limit} bytes")
        if kind == "image":
            mime, extension = image_mime(data)
            if not mime:
                raise ValueError("Unsupported image format")
            filename = f"image.{extension}"
        form = aiohttp.FormData()
        form.add_field("file", data, filename=filename, content_type=mime)
        source = await self.account.request("POST", "/uploads", data=form)
        job = await self.submit_send(
            {
                "threadId": group,
                "kind": kind,
                "sourceId": source["id"],
                "standardSourceId": None,
                "thumbnailSourceId": None,
                "playSeconds": None,
                "durationMs": None,
            },
            key,
        )
        deadline = time.monotonic() + 65
        while (
            job.get("state") not in MEDIA_TERMINAL_STATES
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(1)
            route = "/media-jobs/" if self.account.modern else "/jobs/"
            job = await self.account.request("GET", route + quote(job["id"], safe=""))
        if (
            job.get("accountId", None if self.account.modern else self.account.id)
            != self.account.id
            or job.get("threadId", None if self.account.modern else group) != group
        ):
            raise RuntimeError("WeChat media job identity mismatch")
        if job.get("state") not in MEDIA_SUCCESS_STATES:
            raise RuntimeError(
                f"WeChat {kind} delivery is unconfirmed ({job.get('state')}); "
                "do not automatically resend"
            )
        note_sent(self.platform_id)
