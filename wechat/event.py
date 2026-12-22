# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""The message event AstrBot replies through."""

import hashlib

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, File, Image, Plain
from astrbot.api.platform import AstrMessageEvent

from .text import outgoing_segments


class NativeWeChatEvent(AstrMessageEvent):
    def __init__(self, message, platform):
        super().__init__(
            message.message_str, message, platform.meta(), message.session_id
        )
        self.platform = platform
        self.delivery = 0

    async def send(self, message: MessageChain):
        segments = outgoing_segments(message.chain, self.platform.send_images)
        if not segments:
            return
        if not self.platform.is_directed(self.message_obj):
            # Context-only messages never get replies (e.g. proactive replies or
            # plugins reacting to every group message); drop instead of failing.
            logger.info("Native WeChat dropped a reply to an unmentioned message")
            return
        await self.platform.ensure_reply_allowed(self.message_obj)
        thread = self.message_obj.session_id
        for kind, value in segments:
            key = hashlib.sha256(
                f"{self.message_obj.message_id}:{self.delivery}".encode()
            ).hexdigest()
            # Only the first text part of the first reply @-mentions the asker.
            mention = self.delivery == 0 and kind == "text"
            self.delivery += 1
            if kind == "text":
                await self.platform.send_text(
                    thread,
                    value,
                    key,
                    self.platform.mention_for(self.message_obj) if mention else None,
                )
            elif kind == "image":
                await self.platform.send_image(thread, value, key)
            else:
                await self.platform.send_file(thread, value, key)
        await super().send(message)

    async def send_streaming(self, generator, use_fallback=False):
        parts = []
        async for message in generator:
            parts.extend(
                part
                for part in message.chain
                if isinstance(part, Plain | Image | File | At)
            )
        if parts:
            await self.send(MessageChain(parts))
