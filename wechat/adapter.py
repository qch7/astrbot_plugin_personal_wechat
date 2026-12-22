# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Platform adapter: polls the local bridge and delivers replies."""

import asyncio
import hashlib
import json
import mimetypes
import re
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

import aiohttp
from astrbot.api import logger
from astrbot.api.message_components import At, File, Image, Plain, Record
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from . import bridge_client as bridge
from .bridge_client import LOCAL_BRIDGE, BridgeHTTPError
from .cron import (
    CRON_ATTEMPT_EXTRA,
    CRON_DELIVERED_EXTRA,
    cron_creator,
    wakeup_session,
)
from .event import NativeWeChatEvent
from .runtime import (
    note_error,
    note_poll,
    note_received,
    note_sent,
    register_adapter,
    unregister_adapter,
)
from .text import (
    clean_markdown,
    image_mime,
    outgoing_segments,
    safe_filename,
    utf16_len,
)

MEMBER_NAME_TTL = 3600
MEMBER_REFRESH_INTERVAL = 600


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
IMAGE_MAX_BYTES = 26214383  # bridge mediaSendMaxBytes.image
MENTION_SEPARATOR = "\u2005"  # WeChat mention terminator (four-per-em space)
QUOTE_APP_MESSAGE_TYPE = 57  # type 49 "reply with quote"
FILE_APP_MESSAGE_TYPE = 6
FILE_MAX_BYTES = 50 * 1024 * 1024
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
THREAD_KIND_TTL = 3600


def is_self_mention(native):
    """Return whether a native message explicitly mentions the bot account."""
    mentions = (native or {}).get("mentions") or {}
    return mentions.get("state") == "known" and mentions.get("self") is True


@register_platform_adapter(
    "native_wechat",
    "本机个人微信：指定群 @ 回复与好友私聊（文字、图片、文件）",
    default_config_tmpl={
        "server_url": "http://127.0.0.1:6174",
        "account_id": "",
        "token_file": "",
        "state_file": "",
        "allowed_groups": [],
        "chat_provider_id": "",
        "context_messages": False,
        "context_skip_prefixes": ["/"],
        "resolve_member_names": True,
        "send_images": True,
        "mention_sender": False,
        "strip_markdown": True,
        "proactive_window_seconds": 120,
        "proactive_messages": False,
        "show_member_ids": True,
        "text_mentions": False,
        "receive_media": True,
        "attach_recent_image_seconds": 120,
        "attach_recent_file_seconds": 120,
        "friend_whitelist": False,
        "allowed_friends": [],
    },
    adapter_display_name="本机个人微信",
    # Shown in the WebUI robot list; the same file is the plugin's logo.
    # AstrBot resolves it next to this module, not in the plugin root.
    logo_path="../logo.png",
    support_streaming_message=False,
)
class NativeWeChatAdapter(Platform):
    def __init__(self, config, settings, event_queue):
        super().__init__(config, event_queue)
        self.allowed_groups = set(config.get("allowed_groups", []))
        if any(not group.endswith("@chatroom") for group in self.allowed_groups):
            raise ValueError("Only explicit WeChat group IDs are supported")
        self.account_id = config["account_id"]
        self.base = config["server_url"].rstrip("/")
        if self.base != LOCAL_BRIDGE:
            raise ValueError("This adapter is restricted to the local bridge")
        self.prefix = bridge.account_prefix(self.account_id)
        self.state_file = Path(config["state_file"])
        # Unmentioned text is only forwarded as group-chat context; replies stay
        # limited to explicit mentions (see reply()).
        self.context_messages = bool(config.get("context_messages", False))
        self.context_skip_prefixes = tuple(
            p for p in config.get("context_skip_prefixes", ["/"]) if p
        )
        self.resolve_member_names = bool(config.get("resolve_member_names", True))
        self.send_images = bool(config.get("send_images", True))
        self.mention_sender = bool(config.get("mention_sender", False))
        self.strip_markdown = bool(config.get("strip_markdown", True))
        # Plugins such as meme managers deliver images through send_by_session;
        # allow that only shortly after a mention in the same allowed group.
        self.proactive_window = max(
            0, int(config.get("proactive_window_seconds", 120) or 0)
        )
        self.recent_mentions = {}
        self.proactive_sent = 0
        # When enabled, any proactive send (scheduled reminders, plugins, the
        # send_message_to_user tool) may reach the allowed groups at any time.
        self.proactive_messages = bool(config.get("proactive_messages", False))
        # Nicknames can be changed to impersonate others; show the WeChat ID.
        self.show_member_ids = bool(config.get("show_member_ids", True))
        # Also treat a typed "@<bot group nickname>" as a mention (WeChat only
        # attaches mention metadata when the member is picked from the list).
        self.text_mentions = bool(config.get("text_mentions", False))
        # Media is group context until an @ refers to a recent image or file.
        self.receive_media = bool(config.get("receive_media", True))
        self.attach_window = max(
            0, int(config.get("attach_recent_image_seconds", 120) or 0)
        )
        self.file_attach_window = max(
            0, int(config.get("attach_recent_file_seconds", 120) or 0)
        )
        # Private chats: every friend may talk to the bot, unless the friend
        # whitelist is enabled; then only allowed_friends (empty = nobody).
        # Only threads the bridge reports as "direct" count as private chats,
        # so system and official accounts never reach the model.
        self.friend_whitelist = bool(config.get("friend_whitelist", False))
        self.allowed_friends = {
            str(friend).strip()
            for friend in config.get("allowed_friends") or []
            if str(friend).strip()
        }
        if any(friend.endswith("@chatroom") for friend in self.allowed_friends):
            raise ValueError("allowed_friends takes WeChat IDs, not group IDs")
        self.thread_kinds = {}
        self.contact_names = {}
        self.media_dir = self.state_file.parent / "media"
        # AstrBot's workspace-scoped file tools may read its temporary directory.
        namespace = hashlib.sha256(str(self.state_file.resolve()).encode()).hexdigest()
        self.file_dir = Path(get_astrbot_temp_path()) / "native_wechat" / namespace[:16]
        self.recent_attachments = {}
        self.attachments_by_server_id = {}
        self.tasks = set()
        self.media_slots = asyncio.Semaphore(4)
        self.modern = False
        self.version_checked_at = None
        self.member_names = {}
        self.member_refreshed = {}
        self.http = None
        self.own_id = ""
        self.started = datetime.now(UTC)
        self.cursor = "0"
        self.seen = []
        self.health_file = self.state_file.with_suffix(".health.json")
        if self.state_file.exists():
            state = json.loads(self.state_file.read_text())
            if state.get("account_id") != self.account_id:
                raise ValueError("State belongs to another account")
            self.cursor = str(bridge.cursor_number(state["cursor"]))
            self.seen = state.get("seen", [])[-2048:]

    def meta(self):
        return PlatformMetadata(
            "native_wechat",
            "Local WeChat text adapter",
            self.config["id"],
            support_streaming_message=False,
            # Lets AstrBot offer send_message_to_user to the model.
            support_proactive_message=self.proactive_messages,
        )

    async def request(self, method, path, **kwargs):
        target = path if path == "/v1/status" else self.prefix + path
        return await bridge.request_local(self.http, method, target, **kwargs)

    async def check_version(self):
        now = time.monotonic()
        if self.version_checked_at is not None and now - self.version_checked_at < 60:
            return
        status = await self.request("GET", "/v1/status")
        modern = bridge.modern_bridge(status)
        if modern != self.modern:
            self.thread_kinds.clear()
            self.contact_names.clear()
        self.modern = modern
        self.version_checked_at = now

    def checkpoint(self, cursor):
        cursor = str(bridge.cursor_number(cursor))
        if int(cursor) < int(self.cursor):
            raise RuntimeError("WeChat cursor moved backwards, check the account data")
        state = {"account_id": self.account_id, "cursor": cursor, "seen": self.seen}
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state))
        temporary.chmod(0o600)
        temporary.replace(self.state_file)
        self.cursor = cursor

    async def event_page(self):
        if self.cursor != "0" or not self.modern:
            try:
                return await self.request(
                    "GET", f"/events?after={self.cursor}&limit={bridge.PAGE_SIZE}"
                )
            except BridgeHTTPError as exc:
                if not self.modern or exc.code != "event_cursor_expired":
                    raise
                logger.warning(
                    "Native WeChat event cursor expired, older events may be missing"
                )
                note_error(
                    self.config["id"], "事件游标已过期，正在恢复，部分历史消息可能缺失"
                )
        cutoff = max(self.started, datetime.now(UTC) - timedelta(seconds=300))
        page = await bridge.recent_page(self.request, self.cursor, cutoff)
        if not page["items"] and page.get("nextCursor") is not None:
            self.checkpoint(page["nextCursor"])
        return page

    def friend_permitted(self, thread):
        """Whether the friend policy admits a private thread ID (kind unchecked)."""
        return (
            isinstance(thread, str)
            and bool(thread)
            and not thread.endswith("@chatroom")
            and thread != self.own_id
            and (not self.friend_whitelist or thread in self.allowed_friends)
        )

    def is_private_thread(self, thread):
        """A permitted friend whose chat was recently verified as direct."""
        if not self.friend_permitted(thread):
            return False
        cached = self.thread_kinds.get(thread)
        return bool(cached) and cached[0] == "direct" and cached[1] > time.monotonic()

    def thread_permitted(self, thread):
        """Approved group or verified private chat (uses cached lookups only)."""
        return thread in self.allowed_groups or self.is_private_thread(thread)

    async def thread_allowed(self, thread):
        """Like thread_permitted(), looking up the chat kind when needed.

        Transient bridge failures propagate (the poll loop retries); a chat
        the bridge does not know is remembered as not private.
        """
        if thread in self.allowed_groups:
            return True
        if not self.friend_permitted(thread):
            return False
        if self.http and not self.http.closed:
            await self.check_version()
        cached = self.thread_kinds.get(thread)
        if not cached or cached[1] <= time.monotonic():
            try:
                info = await self.request("GET", "/threads/" + quote(thread, safe=""))
                kind = info.get("kind") if info.get("id") == thread else None
                if self.modern and kind == "direct":
                    kind = None
                    if (
                        bridge.private_peer(info)
                        and info.get("accountId") == self.account_id
                        and info.get("peerId") == thread
                    ):
                        contact = await self.request(
                            "GET", "/contacts/" + quote(thread, safe="")
                        )
                        if (
                            (contact.get("username") or contact.get("id")) == thread
                            and contact.get("relation") == "friend"
                            and not contact.get("blocked")
                            and bridge.private_peer({**contact, "kind": "direct"})
                        ):
                            kind = "direct"
            except BridgeHTTPError as exc:
                if exc.status != 404:
                    raise
                kind = None
            ttl = (300 if kind == "direct" else 30) if self.modern else THREAD_KIND_TTL
            self.thread_kinds[thread] = (kind, time.monotonic() + ttl)
        return self.is_private_thread(thread)

    def is_directed(self, source):
        """Whether a message may be answered: private chats, or a group @."""
        return source.type == MessageType.FRIEND_MESSAGE or self.is_mentioned(
            source.raw_message
        )

    def cached_name(self, group, username):
        cached = self.member_names.get((group, username))
        return cached[0] if cached else None

    def is_mentioned(self, native):
        """Explicit WeChat mention metadata, or a typed @<bot nickname> when enabled."""
        if ((native or {}).get("mentions") or {}).get("all") is True:
            return False
        if is_self_mention(native):
            return True
        if not self.text_mentions or not self.own_id:
            return False
        name = self.cached_name((native or {}).get("threadId"), self.own_id)
        if not name or name == self.own_id:
            return False
        pattern = "@" + re.escape(name) + r"(?:\s|$)"  # \s covers U+2005
        return re.search(pattern, (native or {}).get("body") or "") is not None

    def display_name(self, name, username):
        if self.show_member_ids and name and name != username:
            return f"{name}({username})"
        return name or username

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

    def convert(self, native, origin, require_mention=True):
        """Admit only fresh messages in approved groups or private chats.

        Args:
            native: Canonical native message from the authenticated bridge.
            origin: Event origin supplied by the bridge.
            require_mention: When False, unmentioned group text and media are
                admitted as context only (no At component, so AstrBot does not
                wake the model), except text starting with a skipped command
                prefix. Group media cannot carry an @ and is never answered.
                Private chats need no mention: every message is answered.

        Returns:
            An AstrBot message, or None when the message is outside the policy.
            Media messages carry a text placeholder until attach_media().
            Private chats are admitted only after thread_allowed() verified them.
        """
        kind = self.message_kind(native)
        thread = native.get("threadId")
        private = thread not in self.allowed_groups and self.is_private_thread(thread)
        if (
            kind is None
            or origin != "live"
            or native.get("accountId") != self.account_id
            or not (thread in self.allowed_groups or private)
            or native.get("direction") != "incoming"
            or not native.get("senderId")
            or native.get("senderId") == self.own_id
            or (private and native.get("senderId") != thread)
            or (kind == "text" and not native.get("body"))
            or native.get("recall")
        ):
            return None
        mentioned = kind == "text" and not private and self.is_mentioned(native)
        if not (mentioned or private) and (
            require_mention
            or (
                kind == "text"
                and native["body"].lstrip().startswith(self.context_skip_prefixes)
            )
        ):
            return None
        try:
            created = datetime.fromisoformat(native["createdAt"])
            if (
                created < self.started
                or (datetime.now(UTC) - created).total_seconds() > 300
            ):
                return None
        except (KeyError, TypeError, ValueError):
            return None
        message = AstrBotMessage()
        message.type = (
            MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
        )
        message.self_id = self.own_id
        message.session_id = thread
        message.group_id = "" if private else thread
        message.message_id = native["id"]
        message.sender = MessageMember(native["senderId"], native["senderId"])
        message.wechat_kind = kind
        if kind == "text":
            message.message_str = native["body"]
            message.message = (
                [At(qq=self.own_id), Plain(native["body"])]
                if mentioned
                else [Plain(native["body"])]
            )
        else:
            message.message_str = MEDIA_PLACEHOLDERS[kind]
            message.message = [Plain(MEDIA_PLACEHOLDERS[kind])]
        message.timestamp = int(created.timestamp())
        message.raw_message = native
        return message

    async def run(self):
        token = Path(self.config["token_file"]).read_text().strip()
        self.http = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=30),
            trust_env=False,
        )
        platform_id = self.config.get("id", "")
        register_adapter(platform_id, self)
        try:
            while True:
                try:
                    await self.check_version()
                    account = await self.request("GET", "")
                    if not account.get("authenticated") or not account.get(
                        "ownUsername"
                    ):
                        raise RuntimeError("WeChat account is not authenticated")
                    if account.get("id", self.account_id) != self.account_id:
                        raise RuntimeError(
                            "WeChat account ID mismatch, use its canonical ID"
                        )
                    if self.own_id and self.own_id != account["ownUsername"]:
                        raise RuntimeError(
                            "WeChat account changed, check bindings and restart the adapter"
                        )
                    self.own_id = account["ownUsername"]
                    self.health_file.parent.mkdir(parents=True, exist_ok=True)
                    self.health_file.write_text(
                        json.dumps(
                            {
                                "updated_at": time.time(),
                                "connected": account.get("connection"),
                                "cursor": self.cursor,
                            }
                        )
                    )
                    self.health_file.chmod(0o600)
                    page = await self.event_page()
                    note_poll(platform_id)
                    for event in page["items"]:
                        message = None
                        if bridge.cursor_number(event["cursor"]) <= int(self.cursor):
                            continue
                        data = event.get("data") or {}
                        if not isinstance(data, dict):
                            data = {}
                        thread = data.get("threadId")
                        if event["kind"] == "contact.updated":
                            contact = data.get("contactId")
                            if isinstance(contact, str):
                                self.thread_kinds.pop(contact, None)
                                self.contact_names.pop(contact, None)
                            else:
                                self.thread_kinds.clear()
                                self.contact_names.clear()
                        if (
                            event["kind"] == "message.committed"
                            and data.get("origin") == "live"
                            and data.get("direction") != "outgoing"
                            and isinstance(data.get("messageId"), str)
                            and await self.thread_allowed(thread)
                        ):
                            native = await self.request(
                                "GET", "/messages/" + quote(data["messageId"], safe="")
                            )
                            if (
                                native.get("id") != data["messageId"]
                                or native.get("threadId") != data["threadId"]
                            ):
                                raise RuntimeError("WeChat message identity mismatch")
                            if native["id"] not in self.seen:
                                self.remember_attachment(native)
                                if (
                                    self.text_mentions
                                    and self.own_id
                                    and thread in self.allowed_groups
                                ):
                                    # Cache the bot's own nickname for typed @s.
                                    await self.member_name(
                                        native["threadId"], self.own_id
                                    )
                                message = self.convert(
                                    native,
                                    data.get("origin"),
                                    require_mention=not self.context_messages,
                                )
                                if message:
                                    await self.describe_people(message, native)
                                    self.seen = (self.seen + [native["id"]])[-2048:]
                        # Checkpoint before dispatch to avoid repeated replies after a crash.
                        self.checkpoint(event["cursor"])
                        if message:
                            attachment_ref = self.referenced_attachment(message)
                            quoted_file = self.quoted_file(message)
                            if (
                                message.wechat_kind in MEDIA_VARIANTS
                                or attachment_ref
                                or quoted_file
                            ):
                                # Downloads may wait for the bridge; never stall
                                # the event loop for later messages.
                                self.spawn(
                                    self.finish_and_commit(message, attachment_ref)
                                )
                            else:
                                self.dispatch(message)
                    await asyncio.sleep(
                        1 if len(page["items"]) < bridge.PAGE_SIZE else 0
                    )
                except asyncio.CancelledError:
                    raise
                except (
                    aiohttp.ClientError,
                    TimeoutError,
                    RuntimeError,
                    ValueError,
                    KeyError,
                    OSError,
                ) as exc:
                    if isinstance(exc, (aiohttp.ClientError, TimeoutError)):
                        self.version_checked_at = None
                    logger.error("Native WeChat receive failed: %s", str(exc))
                    note_error(platform_id, exc)
                    await asyncio.sleep(5)
        finally:
            unregister_adapter(platform_id, self)
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.http.close()

    def dispatch(self, message):
        self.commit_event(NativeWeChatEvent(message, self))
        note_received(self.config.get("id", ""))
        if message.type == MessageType.FRIEND_MESSAGE:
            self.recent_mentions[message.session_id] = (time.monotonic(), message)
            logger.info("Native WeChat admitted one private message")
        elif self.is_mentioned(message.raw_message):
            self.recent_mentions[message.session_id] = (time.monotonic(), message)
            logger.info("Native WeChat admitted one mentioned group message")
        else:
            logger.debug("Native WeChat forwarded one group context message")

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def remember_attachment(self, native):
        """Track incoming images/files for a later @ or quote in the same chat.

        Private images are only kept for quotes. A file also accompanies the
        next private question, which may arrive while its download is running.
        """
        kind = self.message_kind(native)
        if (
            kind not in ("image", "file")
            or native.get("direction") != "incoming"
            or not self.thread_permitted(native.get("threadId"))
        ):
            return
        if native["threadId"] in self.allowed_groups or kind == "file":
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
        if message.wechat_kind != "text" or not self.is_directed(message):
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
            and self.is_directed(message)
            and quoted.get("type") == 49
            and quoted.get("appMessageType") == FILE_APP_MESSAGE_TYPE
            and bool(quoted.get("serverId"))
        )

    async def resolve_quoted_file(self, message):
        """Find a quoted original in this chat's saved history after a restart."""
        if not self.quoted_file(message):
            return None
        native = message.raw_message
        thread = native["threadId"]
        if not await self.thread_allowed(thread):
            return None
        quoted = native["quote"]
        cursor = None
        for _ in range(10):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = await self.request(
                "GET",
                "/threads/" + quote(thread, safe="") + "/messages?" + urlencode(params),
            )
            for original in page.get("items", []):
                if str(original.get("serverId")) != str(quoted["serverId"]):
                    continue
                if (
                    original.get("accountId") != self.account_id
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

    async def finish_and_commit(self, message, attachment_ref=None):
        async with self.media_slots:
            await self._finish_media(message, attachment_ref)

    async def _finish_media(self, message, attachment_ref):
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
        self.dispatch(message)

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
                page = await self.request(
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
            if kind == "file" or self.modern:
                for variant in variants:
                    asset = assets.get(variant)
                    if not asset:
                        continue
                    if asset.get("accountId", self.account_id) != self.account_id or (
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
                        await self.request(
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
        data = await self.request_bytes(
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

    async def request_bytes(self, path, limit):
        """Read a whole response body (a single read() may return only part)."""
        async with self.http.get(
            self.base + self.prefix + path, allow_redirects=False
        ) as response:
            if response.status != 200:
                raise BridgeHTTPError(response.status)
            data = await bridge.read_bytes(response, limit)
        if not data:
            raise ValueError("WeChat media is empty")
        return data

    async def ensure_reply_allowed(self, source):
        """Re-read the source so recalled or ineligible messages get no reply."""
        if not await self.thread_allowed(source.session_id):
            raise ValueError("Reply target is not approved")
        current = await self.request(
            "GET", "/messages/" + quote(source.message_id, safe="")
        )
        if not self.convert(current, "live", require_mention=True):
            raise ValueError("Original message is no longer eligible for a reply")

    async def reply(self, source, text, key, mention=None):
        await self.ensure_reply_allowed(source)
        await self.send_text(source.session_id, text, key, mention)

    async def person_name(self, thread, username):
        """Group nickname in groups, contact name in private chats."""
        if thread in self.allowed_groups:
            return await self.member_name(thread, username)
        return await self.contact_name(username)

    async def describe_people(self, message, native):
        """Name the sender and mentioned members as nickname(WeChat ID).

        The plain nickname is kept on the message for @-mentions in replies;
        the model only sees the ID-qualified form, so renamed members cannot
        impersonate each other.
        """
        group, sender = native["threadId"], native["senderId"]
        name = await self.person_name(group, sender)
        message.wechat_sender_name = name
        message.sender = MessageMember(sender, self.display_name(name, sender))
        notes = []
        mentions = native.get("mentions") or {}
        others = [
            uid
            for uid in mentions.get("userIds") or []
            if isinstance(uid, str) and uid not in (self.own_id, sender)
        ]
        if others and self.show_member_ids:
            labels = [
                self.display_name(await self.member_name(group, uid), uid)
                for uid in others[:20]
            ]
            notes.append("（这条消息@了：" + "、".join(labels) + "）")
        quoted = native.get("quote") if native.get("type") == 49 else None
        if isinstance(quoted, dict):
            author = quoted.get("senderId")
            if author == self.own_id:
                who = "你（机器人）"
            elif isinstance(author, str) and author:
                who = self.display_name(await self.person_name(group, author), author)
            else:
                who = "某人"
            text = quoted.get("embeddedText")
            if quoted.get("type") == 3:
                text = "[图片]"
            elif quoted.get("type") == 34:
                text = "[语音]"
            elif not isinstance(text, str) or not text.strip():
                text = "[消息]"
            text = text.strip()
            if len(text) > 120:
                text = text[:120] + "…"
            notes.append(f"（引用了 {who} 的消息：{text}）")
        if not notes:
            return
        note = "\n" + "\n".join(notes)
        message.message_str += note
        for part in message.message:
            if isinstance(part, Plain):
                part.text += note
                break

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
            or user_id == self.own_id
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
                label = await self.member_name(group, value)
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
            return await self.request(
                "POST", "/sends", headers={"Idempotency-Key": key}, json=body
            )
        except (TimeoutError, aiohttp.ClientConnectionError):
            if not self.modern:
                raise
            try:
                return await self.request(
                    "GET", "/sends/by-idempotency-key?" + urlencode({"key": key})
                )
            except (RuntimeError, TimeoutError, ValueError, aiohttp.ClientError) as exc:
                raise RuntimeError(
                    "WeChat delivery is unconfirmed; do not automatically resend"
                ) from exc

    async def send_text(self, group, text, key, mention=None):
        """Send text (a str or token list); `mention` @s that user first.

        `group` is the thread: an allowed group or a verified private chat,
        where @-mentions do not exist and are dropped.
        """
        if not self.thread_permitted(group):
            raise ValueError("Reply target is not approved")
        tokens = [("plain", text)] if isinstance(text, str) else list(text)
        if group not in self.allowed_groups:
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
            intent = await self.request("GET", "/sends/" + quote(intent["id"], safe=""))
        if (
            intent.get("accountId", None if self.modern else self.account_id)
            != self.account_id
            or intent.get("destination", None if self.modern else group) != group
        ):
            raise RuntimeError("WeChat send receipt identity mismatch")
        if intent["state"] not in ("accepted", "sent", "server_accepted"):
            raise RuntimeError(
                "WeChat delivery is unconfirmed; do not automatically resend"
            )
        note_sent(self.config.get("id", ""))

    async def send_image(self, group, image, key):
        """Upload one image to the bridge and send it to an allowed thread."""
        await self.send_media(group, image, key, "image")

    async def send_file(self, group, file, key):
        """Upload a File component while preserving its display name."""
        await self.send_media(group, file, key, "file")

    async def send_media(self, group, component, key, kind):
        """Send an attachment once and verify the account-scoped media job."""
        if not self.thread_permitted(group):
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
        source = await self.request("POST", "/uploads", data=form)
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
            route = "/media-jobs/" if self.modern else "/jobs/"
            job = await self.request("GET", route + quote(job["id"], safe=""))
        if (
            job.get("accountId", None if self.modern else self.account_id)
            != self.account_id
            or job.get("threadId", None if self.modern else group) != group
        ):
            raise RuntimeError("WeChat media job identity mismatch")
        if job.get("state") not in MEDIA_SUCCESS_STATES:
            raise RuntimeError(
                f"WeChat {kind} delivery is unconfirmed ({job.get('state')}); "
                "do not automatically resend"
            )
        note_sent(self.config.get("id", ""))

    async def member_name(self, group, username):
        """Resolve a member's group nickname, falling back to the WeChat ID.

        Names are cached for an hour. A member missing from the bridge's cache
        triggers at most one member refresh per group every ten minutes; any
        failure keeps the ID so message handling never blocks on names.
        """
        if not self.resolve_member_names:
            return username
        key = (group, username)
        cached = self.member_names.get(key)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        path = (
            "/groups/" + quote(group, safe="") + "/members/" + quote(username, safe="")
        )
        name = None
        try:
            lookup = await self.request("GET", path)
            member = lookup.get("member") if lookup.get("state") == "present" else None
            if member:
                for field in ("roomDisplayName", "displayName", "mentionName"):
                    value = member.get(field)
                    if isinstance(value, str) and value.strip():
                        name = value.strip()
                        break
            elif (
                time.monotonic() - self.member_refreshed.get(group, -1e9)
                > MEMBER_REFRESH_INTERVAL
            ):
                self.member_refreshed[group] = time.monotonic()
                await self.request(
                    "POST",
                    "/groups/" + quote(group, safe="") + "/members/refresh",
                    json={},
                )
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
            logger.warning("Could not resolve WeChat member name: %s", str(exc))
        # Unresolved names are retried soon, e.g. after a member refresh lands.
        ttl = MEMBER_NAME_TTL if name else 60
        name = name or username
        self.member_names[key] = (name, time.monotonic() + ttl)
        return name

    async def contact_name(self, username):
        """Resolve a friend's display name, falling back to the WeChat ID."""
        if not self.resolve_member_names:
            return username
        cached = self.contact_names.get(username)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        name = None
        try:
            contact = await self.request("GET", "/contacts/" + quote(username, safe=""))
            for field in ("displayName", "remark", "nickname"):
                value = contact.get(field)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    break
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
            logger.warning("Could not resolve WeChat contact name: %s", str(exc))
        ttl = MEMBER_NAME_TTL if name else 60
        name = name or username
        self.contact_names[username] = (name, time.monotonic() + ttl)
        return name

    def cron_event(self, thread, message_type=MessageType.GROUP_MESSAGE):
        """Match legacy cron events and 4.30 wakeups by their exact target."""
        try:
            from astrbot.core.platform.astr_message_event import (
                current_message_event,
            )
        except ImportError:
            return None
        event = current_message_event.get()
        if event is None:
            return None
        session = f"{self.config['id']}:{message_type.value}:{thread}"
        if event.get_platform_name() == "cron":
            target = (event.get_extra("cron_payload") or {}).get("session")
        else:
            target = wakeup_session(event)
        return event if target == session else None

    def cron_payload(self, thread, message_type=MessageType.GROUP_MESSAGE):
        event = self.cron_event(thread, message_type)
        return (event.get_extra("cron_payload") or {}) if event else None

    async def send_by_session(self, session, message_chain):
        """Deliver proactive messages to an allowed group or private chat.

        With proactive_messages enabled, anything may be sent to an allowed
        thread (scheduled reminders, plugins, send_message_to_user). Otherwise
        only follow-ups (e.g. memes) within proactive_window_seconds of a
        mention or private message are allowed. Scheduled reminders in groups
        @-mention their creator.
        """
        group = getattr(session, "session_id", None)
        message_type = getattr(session, "message_type", None)
        if message_type == MessageType.GROUP_MESSAGE:
            allowed = group in self.allowed_groups
        elif message_type == MessageType.FRIEND_MESSAGE:
            allowed = group not in self.allowed_groups and await self.thread_allowed(
                group
            )
        else:
            allowed = False
        if not allowed:
            raise ValueError(
                "Proactive sending is limited to allowed WeChat groups and friends"
            )
        recent = self.recent_mentions.get(group)
        in_window = bool(
            recent and time.monotonic() - recent[0] <= self.proactive_window
        )
        if not self.proactive_messages and not in_window:
            raise ValueError(
                "Proactive sending is limited to groups mentioned in the last "
                f"{self.proactive_window} seconds"
            )
        segments = outgoing_segments(message_chain.chain, self.send_images)
        if not segments:
            return
        if not self.proactive_messages:
            await self.ensure_reply_allowed(recent[1])
        mention = None
        cron = self.cron_event(group, message_type)
        explicit = any(
            k == "at" for kind, value in segments if kind == "text" for k, _ in value
        )
        if (
            cron
            and self.mention_sender
            and not explicit
            and message_type == MessageType.GROUP_MESSAGE
        ):
            creator = str(await cron_creator(cron) or "")
            name = await self.member_name(group, creator) if creator else None
            # Only @ a creator the group knows (not e.g. WebUI-created jobs).
            if name and name != creator:
                mention = self.make_mention(creator, name)
        if cron:
            # Also suppress fallback on a partial send or lost reply.
            cron.set_extra(CRON_ATTEMPT_EXTRA, True)
        first_text = True
        for kind, value in segments:
            self.proactive_sent += 1
            key = hashlib.sha256(
                f"proactive:{group}:{time.time_ns()}:{self.proactive_sent}".encode()
            ).hexdigest()
            if kind == "text":
                await self.send_text(group, value, key, mention if first_text else None)
                first_text = False
            elif kind == "image":
                await self.send_image(group, value, key)
            else:
                await self.send_file(group, value, key)
        if cron:
            cron.set_extra(CRON_DELIVERED_EXTRA, True)
            logger.info("Native WeChat delivered a scheduled message to %s", group)

    async def terminate(self):
        if self.http and not self.http.closed:
            await self.http.close()
