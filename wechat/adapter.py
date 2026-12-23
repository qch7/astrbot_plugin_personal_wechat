# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Platform adapter: polls the local bridge and hands messages to AstrBot."""

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import aiohttp
from astrbot.api import logger
from astrbot.api.message_components import At, Plain
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)

from . import bridge_client as bridge
from . import cron, storage
from .access import AccessPolicy
from .event import NativeWeChatEvent
from .media import MEDIA_PLACEHOLDERS, MediaReceiver
from .names import NameDirectory
from .runtime import (
    note_error,
    note_poll,
    note_received,
    register_adapter,
    unregister_adapter,
)
from .sender import MessageSender
from .text import outgoing_segments


@register_platform_adapter(
    "native_wechat",
    "本机个人微信：指定群 @ 回复与好友私聊（文字、图片、文件）",
    default_config_tmpl={
        "server_url": "http://127.0.0.1:6174",
        "account_id": "",
        "token_file": "",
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
        if config["server_url"].rstrip("/") != bridge.LOCAL_BRIDGE:
            raise ValueError("This adapter is restricted to the local bridge")
        self.platform_id = config.get("id", "")
        self.state_file = storage.state_path(self.platform_id)
        storage.adopt_legacy_state(self.state_file, config.get("state_file"))
        groups = set(config.get("allowed_groups", []))
        self.account = bridge.BridgeAccount(config["account_id"])
        self.names = NameDirectory(self.account, groups, config)
        self.policy = AccessPolicy(self.account, self.names, groups, config)
        self.media = MediaReceiver(self.account, self.policy, self.platform_id, config)
        self.sender = MessageSender(self.account, self.policy, self.names, config)
        # Unmentioned text is only forwarded as group-chat context; replies stay
        # limited to explicit mentions (see ensure_reply_allowed()).
        self.context_messages = bool(config.get("context_messages", False))
        self.context_skip_prefixes = tuple(
            p for p in config.get("context_skip_prefixes", ["/"]) if p
        )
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
        self.tasks = set()
        self.started = datetime.now(UTC)
        self.cursor = "0"
        self.seen = []
        self.health_file = self.state_file.with_suffix(".health.json")
        if self.state_file.exists():
            state = json.loads(self.state_file.read_text())
            if state.get("account_id") != self.account.id:
                raise ValueError(f"State belongs to another account: {self.state_file}")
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

    async def run(self):
        self.account.open(Path(self.config["token_file"]).read_text().strip())
        register_adapter(self.platform_id, self)
        try:
            while True:
                try:
                    full_page = await self.poll()
                    await asyncio.sleep(0 if full_page else 1)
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
                        self.account.version_checked_at = None
                    logger.error("Native WeChat receive failed: %s", str(exc))
                    note_error(self.platform_id, exc)
                    await asyncio.sleep(5)
        finally:
            unregister_adapter(self.platform_id, self)
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.account.close()

    async def poll(self):
        """Handle one page of events; return whether more are likely waiting."""
        await self.policy.refresh_version()
        await self.check_account()
        page = await self.event_page()
        note_poll(self.platform_id)
        for event in page["items"]:
            await self.handle_event(event)
        return len(page["items"]) >= bridge.PAGE_SIZE

    async def check_account(self):
        """Confirm the signed-in account is still the configured one."""
        account = await self.account.request("GET", "")
        if not account.get("authenticated") or not account.get("ownUsername"):
            raise RuntimeError("WeChat account is not authenticated")
        if account.get("id", self.account.id) != self.account.id:
            raise RuntimeError("WeChat account ID mismatch, use its canonical ID")
        if self.account.own_id and self.account.own_id != account["ownUsername"]:
            raise RuntimeError(
                "WeChat account changed, check bindings and restart the adapter"
            )
        self.account.own_id = account["ownUsername"]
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

    async def handle_event(self, event):
        if bridge.cursor_number(event["cursor"]) <= int(self.cursor):
            return
        data = event.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if event["kind"] == "contact.updated":
            contact = data.get("contactId")
            self.policy.forget_contact(contact if isinstance(contact, str) else None)
        message = None
        # agent-wechat 4.x commits an incoming file while WeChat is still
        # uploading it (appMessageType 74), then updates that same message.
        uploaded = (
            event["kind"] == "message.updated"
            and data.get("change") == "file_upload_completed"
        )
        if (
            (event["kind"] == "message.committed" or uploaded)
            and data.get("origin") == "live"
            and data.get("direction") != "outgoing"
            and isinstance(data.get("messageId"), str)
            and await self.policy.thread_allowed(data.get("threadId"))
        ):
            message = await self.admit(
                data, event.get("createdAt") if uploaded else None
            )
        # Checkpoint before dispatch to avoid repeated replies after a crash.
        self.checkpoint(event["cursor"])
        if not message:
            return
        attachment_ref = self.media.referenced_attachment(message)
        if self.media.needs_download(message, attachment_ref):
            # Downloads may wait for the bridge; never stall the event loop
            # for later messages.
            self.spawn(self.finish_and_commit(message, attachment_ref))
        else:
            self.dispatch(message)

    async def admit(self, data, available_at=None):
        """Read an arrived message once; return it converted, or None."""
        native = await self.account.request(
            "GET", "/messages/" + quote(data["messageId"], safe="")
        )
        if (
            native.get("id") != data["messageId"]
            or native.get("threadId") != data["threadId"]
        ):
            raise RuntimeError("WeChat message identity mismatch")
        if native["id"] in self.seen:
            return None
        self.media.remember_attachment(native)
        if (
            self.policy.text_mentions
            and self.account.own_id
            and native["threadId"] in self.policy.allowed_groups
        ):
            # Cache the bot's own nickname for typed @s.
            await self.names.member_name(native["threadId"], self.account.own_id)
        message = self.convert(
            native,
            data["origin"],
            require_mention=not self.context_messages,
            available_at=available_at,
        )
        if message:
            await self.names.describe_people(message, native)
            self.seen = (self.seen + [native["id"]])[-2048:]
        return message

    def checkpoint(self, cursor):
        cursor = str(bridge.cursor_number(cursor))
        if int(cursor) < int(self.cursor):
            raise RuntimeError("WeChat cursor moved backwards, check the account data")
        state = {"account_id": self.account.id, "cursor": cursor, "seen": self.seen}
        storage.write_private(self.state_file, json.dumps(state))
        self.cursor = cursor

    async def event_page(self):
        if self.cursor != "0" or not self.account.modern:
            try:
                return await self.account.request(
                    "GET", f"/events?after={self.cursor}&limit={bridge.PAGE_SIZE}"
                )
            except bridge.BridgeHTTPError as exc:
                if not self.account.modern or exc.code != "event_cursor_expired":
                    raise
                logger.warning(
                    "Native WeChat event cursor expired, older events may be missing"
                )
                note_error(
                    self.config["id"], "事件游标已过期，正在恢复，部分历史消息可能缺失"
                )
        cutoff = max(self.started, datetime.now(UTC) - timedelta(seconds=300))
        page = await bridge.recent_page(self.account.request, self.cursor, cutoff)
        if not page["items"] and page.get("nextCursor") is not None:
            self.checkpoint(page["nextCursor"])
        return page

    def convert(self, native, origin, require_mention=True, available_at=None):
        """Admit only fresh messages in approved groups or private chats.

        Args:
            native: Canonical native message from the authenticated bridge.
            origin: Event origin supplied by the bridge.
            require_mention: When False, unmentioned group text and media are
                admitted as context only (no At component, so AstrBot does not
                wake the model), except text starting with a skipped command
                prefix. Group media cannot carry an @ and is never answered.
                Private chats need no mention: every message is answered.
            available_at: When a message's content arrived after the message
                itself (a finished file upload). Freshness counts from then.

        Returns:
            An AstrBot message, or None when the message is outside the policy.
            Media messages carry a text placeholder until attach_media().
            Private chats are admitted only after thread_allowed() verified them.
        """
        kind = self.media.message_kind(native)
        thread = native.get("threadId")
        private = (
            thread not in self.policy.allowed_groups
            and self.policy.is_private_thread(thread)
        )
        if (
            kind is None
            or origin != "live"
            or native.get("accountId") != self.account.id
            or not (thread in self.policy.allowed_groups or private)
            or native.get("direction") != "incoming"
            or not native.get("senderId")
            or native.get("senderId") == self.account.own_id
            or (private and native.get("senderId") != thread)
            or (kind == "text" and not native.get("body"))
            or native.get("recall")
        ):
            return None
        mentioned = kind == "text" and not private and self.policy.is_mentioned(native)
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
            arrived = datetime.fromisoformat(available_at) if available_at else created
            if (
                arrived < self.started
                or (datetime.now(UTC) - arrived).total_seconds() > 300
            ):
                return None
        except (KeyError, TypeError, ValueError):
            return None
        message = AstrBotMessage()
        message.type = (
            MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
        )
        message.self_id = self.account.own_id
        message.session_id = thread
        message.group_id = "" if private else thread
        message.message_id = native["id"]
        message.sender = MessageMember(native["senderId"], native["senderId"])
        message.wechat_kind = kind
        if kind == "text":
            message.message_str = native["body"]
            message.message = (
                [At(qq=self.account.own_id), Plain(native["body"])]
                if mentioned
                else [Plain(native["body"])]
            )
        else:
            message.message_str = MEDIA_PLACEHOLDERS[kind]
            message.message = [Plain(MEDIA_PLACEHOLDERS[kind])]
        message.timestamp = int(created.timestamp())
        message.available_at = available_at
        message.raw_message = native
        return message

    def dispatch(self, message):
        self.commit_event(NativeWeChatEvent(message, self))
        note_received(self.platform_id)
        if message.type == MessageType.FRIEND_MESSAGE:
            self.recent_mentions[message.session_id] = (time.monotonic(), message)
            logger.info("Native WeChat admitted one private message")
        elif self.policy.is_mentioned(message.raw_message):
            self.recent_mentions[message.session_id] = (time.monotonic(), message)
            logger.info("Native WeChat admitted one mentioned group message")
        else:
            logger.debug("Native WeChat forwarded one group context message")

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def finish_and_commit(self, message, attachment_ref=None):
        async with self.media.slots:
            await self.media.finish(message, attachment_ref)
            self.dispatch(message)

    async def ensure_reply_allowed(self, source):
        """Re-read the source so recalled or ineligible messages get no reply."""
        if not await self.policy.thread_allowed(source.session_id):
            raise ValueError("Reply target is not approved")
        current = await self.account.request(
            "GET", "/messages/" + quote(source.message_id, safe="")
        )
        if not self.convert(
            current,
            "live",
            require_mention=True,
            available_at=getattr(source, "available_at", None),
        ):
            raise ValueError("Original message is no longer eligible for a reply")

    async def reply(self, source, text, key, mention=None):
        await self.ensure_reply_allowed(source)
        await self.sender.send_text(source.session_id, text, key, mention)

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
            allowed = group in self.policy.allowed_groups
        elif message_type == MessageType.FRIEND_MESSAGE:
            allowed = (
                group not in self.policy.allowed_groups
                and await self.policy.thread_allowed(group)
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
        segments = outgoing_segments(message_chain.chain, self.sender.send_images)
        if not segments:
            return
        if not self.proactive_messages:
            await self.ensure_reply_allowed(recent[1])
        mention = None
        event = cron.current_event(f"{self.config['id']}:{message_type.value}:{group}")
        explicit = any(
            k == "at" for kind, value in segments if kind == "text" for k, _ in value
        )
        if (
            event
            and self.sender.mention_sender
            and not explicit
            and message_type == MessageType.GROUP_MESSAGE
        ):
            creator = str(await cron.cron_creator(event) or "")
            name = await self.names.member_name(group, creator) if creator else None
            # Only @ a creator the group knows (not e.g. WebUI-created jobs).
            if name and name != creator:
                mention = self.sender.make_mention(creator, name)
        if event:
            # Also suppress fallback on a partial send or lost reply.
            event.set_extra(cron.CRON_ATTEMPT_EXTRA, True)
        first_text = True
        for kind, value in segments:
            self.proactive_sent += 1
            key = hashlib.sha256(
                f"proactive:{group}:{time.time_ns()}:{self.proactive_sent}".encode()
            ).hexdigest()
            await self.sender.send_segment(
                group, kind, value, key, mention if first_text else None
            )
            first_text = first_text and kind != "text"
        if event:
            event.set_extra(cron.CRON_DELIVERED_EXTRA, True)
            logger.info("Native WeChat delivered a scheduled message to %s", group)

    async def terminate(self):
        await self.account.close()
