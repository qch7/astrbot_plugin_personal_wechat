# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Incoming media: remembering, downloading and attaching it to messages."""

import asyncio
import hashlib
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from astrbot.api import logger
from astrbot.api.message_components import File, Image, Plain, Record
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from . import storage
from .bridge_client import FILE_MAX_BYTES, IMAGE_MAX_BYTES
from .text import image_mime, safe_filename

QUOTE_APP_MESSAGE_TYPE = 57  # type 49 "reply with quote"
FILE_APP_MESSAGE_TYPE = 6
MEDIA_MESSAGE_KINDS = {3: "image", 34: "voice", 47: "sticker"}
MEDIA_PLACEHOLDERS = {
    "image": "[图片]",
    "voice": "[语音] ",
    "sticker": "[动画表情]",
    "file": "[文件]",
}
MEDIA_VARIANTS = {
    "image": ("standard", "original", "thumbnail"),
    "voice": ("normal",),
    "file": ("original",),
}
MEDIA_PENDING_STATES = {"pending", "queued", "running", "downloading"}
MEDIA_FILE_TTL = 3600
VOICE_MAX_BYTES = 26214383


class MediaReceiver:
    """Tracks, downloads and attaches incoming images, voice and files."""

    def __init__(self, account, policy, platform_id, config):
        self.account = account
        self.policy = policy
        # Media is group context until an @ refers to a recent image or file.
        self.receive_media = bool(config.get("receive_media", True))
        self.attach_window = max(
            0, int(config.get("attach_recent_image_seconds", 120) or 0)
        )
        self.file_attach_window = max(
            0, int(config.get("attach_recent_file_seconds", 120) or 0)
        )
        self.media_dir = storage.data_dir() / "media"
        # AstrBot's workspace-scoped file tools may read its temporary directory.
        state_file = storage.state_path(platform_id).resolve()
        namespace = hashlib.sha256(str(state_file).encode()).hexdigest()
        self.file_dir = Path(get_astrbot_temp_path()) / "native_wechat" / namespace[:16]
        self.recent_attachments = {}
        self.attachments_by_server_id = {}
        self.slots = asyncio.Semaphore(4)

    def message_kind(self, native):
        """Classify supported text, images, voice, stickers and ordinary files."""
        kind = native.get("type")
        if kind == 1:
            return "text"
        if kind == 49 and native.get("appMessageType") == QUOTE_APP_MESSAGE_TYPE:
            return "text"  # reply with a quote: its body is ordinary text
        if self.receive_media:
            if kind == 49 and native.get("appMessageType") == FILE_APP_MESSAGE_TYPE:
                return "file"
            return MEDIA_MESSAGE_KINDS.get(kind)
        return None

    def remember_attachment(self, native):
        """Track incoming images/files for a later @ or quote in the same chat.

        Private images are only kept for quotes. A file also accompanies the
        next private question, which may arrive while its download is running.
        """
        kind = self.message_kind(native)
        if (
            kind not in ("image", "file")
            or native.get("direction") != "incoming"
            or not self.policy.thread_permitted(native.get("threadId"))
        ):
            return
        if native["threadId"] in self.policy.allowed_groups or kind == "file":
            key = (native["threadId"], native.get("senderId"))
            self.recent_attachments[key] = (time.monotonic(), kind, native["id"])
        if native.get("serverId"):
            key = (native["threadId"], str(native["serverId"]))
            self.attachments_by_server_id[key] = (kind, native["id"])
            while len(self.attachments_by_server_id) > 500:
                self.attachments_by_server_id.pop(
                    next(iter(self.attachments_by_server_id))
                )

    def referenced_attachment(self, message):
        """Return (kind, message ID) for a quoted or recent image/file.

        A quote wins; otherwise use the sender's own latest attachment within
        its configured window, once. Attachments from other chats never match.
        """
        native = message.raw_message
        if message.wechat_kind != "text" or not self.policy.is_directed(message):
            return None
        quoted = native.get("quote") or {}
        if quoted.get("serverId"):
            found = self.attachments_by_server_id.get(
                (native["threadId"], str(quoted["serverId"]))
            )
            if found:
                return found
            if self.quoted_file(message):
                return None
        key = (native["threadId"], native["senderId"])
        recent = self.recent_attachments.get(key)
        if recent:
            window = (
                self.attach_window if recent[1] == "image" else self.file_attach_window
            )
            if window and time.monotonic() - recent[0] <= window:
                self.recent_attachments.pop(key, None)
                return recent[1:]
        return None

    def quoted_file(self, message):
        quoted = message.raw_message.get("quote") or {}
        return (
            message.wechat_kind == "text"
            and self.policy.is_directed(message)
            and quoted.get("type") == 49
            and quoted.get("appMessageType") == FILE_APP_MESSAGE_TYPE
            and bool(quoted.get("serverId"))
        )

    def needs_download(self, message, attachment_ref):
        return bool(
            message.wechat_kind in MEDIA_VARIANTS
            or attachment_ref
            or self.quoted_file(message)
        )

    async def resolve_quoted_file(self, message):
        """Find a quoted original in this chat's saved history after a restart."""
        if not self.quoted_file(message):
            return None
        native = message.raw_message
        thread = native["threadId"]
        if not await self.policy.thread_allowed(thread):
            return None
        quoted = native["quote"]
        cursor = None
        for _ in range(10):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await self.account.request(
                "GET",
                "/threads/" + quote(thread, safe="") + "/messages?" + urlencode(params),
            )
            for original in page.get("items", []):
                if str(original.get("serverId")) != str(quoted["serverId"]):
                    continue
                if (
                    original.get("accountId") != self.account.id
                    or original.get("threadId") != thread
                ):
                    raise RuntimeError("Quoted WeChat file identity mismatch")
                if (
                    original.get("recall")
                    or original.get("direction") != "incoming"
                    or self.message_kind(original) != "file"
                    or (
                        quoted.get("senderId")
                        and quoted["senderId"] != original.get("senderId")
                    )
                ):
                    return None
                result = ("file", original["id"])
                self.attachments_by_server_id[(thread, str(quoted["serverId"]))] = (
                    result
                )
                if len(self.attachments_by_server_id) > 500:
                    self.attachments_by_server_id.pop(
                        next(iter(self.attachments_by_server_id))
                    )
                return result
            next_cursor = page.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return None

    async def finish(self, message, attachment_ref=None):
        """Attach a message's own, recent or quoted media before it is dispatched."""
        try:
            if attachment_ref is None and self.quoted_file(message):
                attachment_ref = await self.resolve_quoted_file(message)
                if attachment_ref is None:
                    label = "[引用文件未能获取，请重新发送原文件]"
                    message.message.append(Plain(label))
                    message.message_str += "\n" + label
            if message.wechat_kind in MEDIA_VARIANTS:
                await self.attach_media(message)
            if attachment_ref:
                await self.attach_media(message, attachment_ref)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # media is best effort; still deliver the text
            logger.warning("Native WeChat media handling failed: %s", str(exc))
            if (
                message.wechat_kind == "file"
                or self.quoted_file(message)
                or (attachment_ref and attachment_ref[0] == "file")
            ):
                label = "[文件]（未能获取）"
                if attachment_ref or self.quoted_file(message):
                    message.message.append(Plain(label))
                    message.message_str += "\n" + label
                else:
                    message.message = [Plain(label)]
                    message.message_str = label

    async def attach_media(self, message, attachment_ref=None):
        """Attach a downloaded Image/Record/File, or an explicit failure label."""
        kind, message_id = attachment_ref or (message.wechat_kind, message.message_id)
        path = await self.download_media(
            message_id, kind, wait=60 if kind == "file" else 15
        )
        if not path and attachment_ref and kind == "image":
            return
        if not path:
            components = [Plain(MEDIA_PLACEHOLDERS[kind].strip() + "（未能获取）")]
        elif kind == "image":
            components = [Image.fromFileSystem(str(path))]
        elif kind == "file":
            name = re.sub(r"^file-[0-9a-f]{24}-", "", path.name)
            components = [Plain(f"[文件：{name}]"), File(name=name, file=str(path))]
        else:
            # AstrBot's speech-to-text replaces the Record with its transcript.
            components = [
                Plain(MEDIA_PLACEHOLDERS["voice"]),
                Record.fromFileSystem(str(path)),
            ]
        if kind == "file":
            label = components[0].text
            message.message_str = (
                message.message_str + "\n" + label if attachment_ref else label
            )
        if attachment_ref:
            message.message.extend(components)
        else:
            message.message = components

    async def download_media(self, message_id, kind, wait=15):
        """Fetch an image/voice/file asset, starting uncached file downloads once.

        Waits up to `wait` seconds while the bridge is still downloading it.
        Returns the file path, or None when no usable asset becomes available.
        """
        variants = MEDIA_VARIANTS[kind]
        deadline = time.monotonic() + wait
        transfer_started = False
        while True:
            try:
                page = await self.account.request(
                    "GET", "/messages/" + quote(message_id, safe="") + "/media"
                )
            except RuntimeError as exc:
                logger.warning("WeChat media lookup failed: %s", str(exc))
                return None
            assets = {
                a.get("variant"): a
                for a in page.get("items") or []
                if a.get("kind") == kind
            }
            if kind == "file" or self.account.modern:
                for variant in variants:
                    asset = assets.get(variant)
                    if not asset:
                        continue
                    if asset.get("accountId", self.account.id) != self.account.id or (
                        asset.get("messageId", message_id) != message_id
                    ):
                        raise RuntimeError("WeChat file asset identity mismatch")
                    sizes = (asset.get("byteLength"), asset.get("advertisedByteLength"))
                    limit = FILE_MAX_BYTES if kind == "file" else IMAGE_MAX_BYTES
                    if any(isinstance(n, int) and n > limit for n in sizes):
                        if kind == "file":
                            logger.warning(
                                "WeChat file exceeds the 50 MiB receive limit"
                            )
                            return None
                        assets.pop(variant)
                        continue
                    if (
                        asset.get("state") == "pending"
                        and not asset.get("jobId")
                        and asset.get("id")
                        and not transfer_started
                        and not any(
                            a.get("jobId") or a.get("state") == "available"
                            for a in assets.values()
                        )
                    ):
                        await self.account.request(
                            "POST",
                            "/messages/"
                            + quote(message_id, safe="")
                            + "/media-transfers",
                            json={
                                "messageId": message_id,
                                "assetId": asset["id"],
                                "quality": "best",
                            },
                        )
                        transfer_started = True
            rank = next(
                (
                    i
                    for i, v in enumerate(variants)
                    if (assets.get(v) or {}).get("state") == "available"
                    and assets[v].get("id")
                ),
                len(variants),
            )
            # Wait for a better variant still downloading, then settle for
            # the best one available (e.g. a thumbnail).
            better_pending = any(
                (assets.get(v) or {}).get("state") in MEDIA_PENDING_STATES
                for v in variants[:rank]
            )
            if not better_pending or time.monotonic() >= deadline:
                if rank < len(variants):
                    return await self.save_asset(assets[variants[rank]], kind)
                return None
            await asyncio.sleep(1)

    async def save_asset(self, asset, kind):
        limit = {
            "image": IMAGE_MAX_BYTES,
            "voice": VOICE_MAX_BYTES,
            "file": FILE_MAX_BYTES,
        }[kind]
        data = await self.account.request_bytes(
            "/media/" + quote(asset["id"], safe="") + "/content", limit
        )
        expected = asset.get("byteLength")
        if isinstance(expected, int) and len(data) != expected:
            logger.warning(
                "WeChat media is incomplete (%d of %d bytes)", len(data), expected
            )
            return None
        checksum = asset.get("sha256")
        if isinstance(checksum, str) and hashlib.sha256(data).hexdigest() != checksum:
            logger.warning("WeChat media checksum does not match")
            return None
        if kind == "image":
            _, extension = image_mime(data)
            if not extension:
                logger.warning("WeChat image asset has an unknown format")
                return None
        elif kind == "voice":
            if data[:4] != b"RIFF":
                logger.warning("WeChat voice asset is not WAV")
                return None
            extension = "wav"
        digest = hashlib.sha256(data).hexdigest()[:24]
        if kind == "file":
            path = (
                self.file_dir / f"file-{digest}-{safe_filename(asset.get('filename'))}"
            )
        else:
            path = self.media_dir / f"{kind}-{digest}.{extension}"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.prune_media()
        # Concurrent references to the same attachment must see complete bytes.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                temporary.chmod(0o600)
                stream.write(data)
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return path

    def prune_media(self):
        cutoff = time.time() - MEDIA_FILE_TTL
        for old in (*self.media_dir.glob("*"), *self.file_dir.glob("*")):
            try:
                if old.is_file() and old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
