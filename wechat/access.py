# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Which chats and messages the bot listens to and may answer."""

import re
import time
from urllib.parse import quote

from astrbot.api.platform import MessageType

from . import bridge_client as bridge

THREAD_KIND_TTL = 3600


def is_self_mention(native):
    """Return whether a native message explicitly mentions the bot account."""
    mentions = (native or {}).get("mentions") or {}
    return mentions.get("state") == "known" and mentions.get("self") is True


class AccessPolicy:
    def __init__(self, account, names, allowed_groups, config):
        self.account = account
        self.names = names
        self.allowed_groups = allowed_groups
        if any(not group.endswith("@chatroom") for group in self.allowed_groups):
            raise ValueError("Only explicit WeChat group IDs are supported")
        # Also treat a typed "@<bot group nickname>" as a mention (WeChat only
        # attaches mention metadata when the member is picked from the list).
        self.text_mentions = bool(config.get("text_mentions", False))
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

    async def refresh_version(self):
        """Check the bridge version; a new generation classifies chats anew."""
        if await self.account.check_version():
            self.forget_contact()

    def forget_contact(self, contact=None):
        """Drop what is cached about one contact, or about all of them."""
        if contact is None:
            self.thread_kinds.clear()
            self.names.contact_names.clear()
        else:
            self.thread_kinds.pop(contact, None)
            self.names.contact_names.pop(contact, None)

    def friend_permitted(self, thread):
        """Whether the friend policy admits a private thread ID (kind unchecked)."""
        return (
            isinstance(thread, str)
            and bool(thread)
            and not thread.endswith("@chatroom")
            and thread != self.account.own_id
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
        if self.account.http and not self.account.http.closed:
            await self.refresh_version()
        cached = self.thread_kinds.get(thread)
        if not cached or cached[1] <= time.monotonic():
            try:
                info = await self.account.request(
                    "GET", "/threads/" + quote(thread, safe="")
                )
                kind = info.get("kind") if info.get("id") == thread else None
                if self.account.modern and kind == "direct":
                    kind = None
                    if (
                        bridge.private_peer(info)
                        and info.get("accountId") == self.account.id
                        and info.get("peerId") == thread
                    ):
                        contact = await self.account.request(
                            "GET", "/contacts/" + quote(thread, safe="")
                        )
                        if (
                            (contact.get("username") or contact.get("id")) == thread
                            and contact.get("relation") == "friend"
                            and not contact.get("blocked")
                            and bridge.private_peer({**contact, "kind": "direct"})
                        ):
                            kind = "direct"
            except bridge.BridgeHTTPError as exc:
                if exc.status != 404:
                    raise
                kind = None
            ttl = (
                (300 if kind == "direct" else 30)
                if self.account.modern
                else THREAD_KIND_TTL
            )
            self.thread_kinds[thread] = (kind, time.monotonic() + ttl)
        return self.is_private_thread(thread)

    def is_directed(self, source):
        """Whether a message may be answered: private chats, or a group @."""
        return source.type == MessageType.FRIEND_MESSAGE or self.is_mentioned(
            source.raw_message
        )

    def is_mentioned(self, native):
        """Explicit WeChat mention metadata, or a typed @<bot nickname> when enabled."""
        if ((native or {}).get("mentions") or {}).get("all") is True:
            return False
        if is_self_mention(native):
            return True
        if not self.text_mentions or not self.account.own_id:
            return False
        name = self.names.cached_name(
            (native or {}).get("threadId"), self.account.own_id
        )
        if not name or name == self.account.own_id:
            return False
        pattern = "@" + re.escape(name) + r"(?:\s|$)"  # \s covers U+2005
        return re.search(pattern, (native or {}).get("body") or "") is not None
