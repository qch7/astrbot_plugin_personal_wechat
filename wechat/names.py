# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Cached group nicknames and contact names."""

import time
from urllib.parse import quote

import aiohttp
from astrbot.api import logger
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageMember

MEMBER_NAME_TTL = 3600
MEMBER_REFRESH_INTERVAL = 600


class NameDirectory:
    def __init__(self, account, allowed_groups, config):
        self.account = account
        self.allowed_groups = allowed_groups
        self.resolve_member_names = bool(config.get("resolve_member_names", True))
        # Nicknames can be changed to impersonate others; show the WeChat ID.
        self.show_member_ids = bool(config.get("show_member_ids", True))
        self.member_names = {}
        self.member_refreshed = {}
        self.contact_names = {}

    def cached_name(self, group, username):
        cached = self.member_names.get((group, username))
        return cached[0] if cached else None

    def display_name(self, name, username):
        if self.show_member_ids and name and name != username:
            return f"{name}({username})"
        return name or username

    async def person_name(self, thread, username):
        """Group nickname in groups, contact name in private chats."""
        if thread in self.allowed_groups:
            return await self.member_name(thread, username)
        return await self.contact_name(username)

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
            lookup = await self.account.request("GET", path)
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
                await self.account.request(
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
            contact = await self.account.request(
                "GET", "/contacts/" + quote(username, safe="")
            )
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
            if isinstance(uid, str) and uid not in (self.account.own_id, sender)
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
            if author == self.account.own_id:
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
