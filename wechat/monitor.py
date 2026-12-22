# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Watches the bridge accounts and alerts other sessions when one goes offline."""

import asyncio
import time

import aiohttp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import bridge_client as bridge


class AccountMonitor:
    def __init__(self, context, config):
        self.context = context
        self.config = config
        # Offline tracking per platform ID, also shown in the panel.
        self.state = {}
        self.task = None

    async def start(self, platforms):
        """Watch the platforms, unless nobody would receive the alerts."""
        await self.stop()
        if platforms and self.sessions():
            self.task = asyncio.create_task(self.watch(platforms))

    async def stop(self):
        if self.task:
            task, self.task = self.task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def sessions(self):
        sessions = self.config.get("alert_sessions") or []
        return [s.strip() for s in sessions if isinstance(s, str) and s.strip()]

    async def account_status(self, platform):
        """Return (online, detail) for a platform's bridge account."""
        if platform.get("server_url", "").rstrip("/") != bridge.LOCAL_BRIDGE:
            return False, "桥接地址无效"
        try:
            account = await bridge.account_get(platform, "", timeout=10)
        except bridge.BridgeHTTPError as exc:
            return False, f"桥接返回 HTTP {exc.status}"
        except (
            TimeoutError,
            OSError,
            aiohttp.ClientError,
            ValueError,
            KeyError,
        ) as exc:
            return False, f"桥接不可达（{type(exc).__name__}）"
        if not account.get("authenticated"):
            return False, "账号已退出登录"
        if account.get("connection") != "online":
            return False, f"连接状态 {account.get('connection')}"
        return True, "在线"

    async def check_accounts(self, platforms, now):
        """Run one offline-alert round."""
        delay = max(30, int(self.config.get("alert_after_seconds", 120) or 120))
        for platform in platforms:
            entry = self.state.setdefault(
                platform["id"], {"since": None, "alerted": False}
            )
            online, detail = await self.account_status(platform)
            entry.update(detail=detail, checked_at=time.time())
            if online:
                if entry["alerted"]:
                    await self.alert(f"✅ 微信机器人（{platform['id']}）已恢复在线。")
                entry.update(since=None, alerted=False)
                continue
            if entry["since"] is None:
                entry["since"] = now
            if not entry["alerted"] and now - entry["since"] >= delay:
                entry["alerted"] = True
                await self.alert(
                    f"⚠️ 微信机器人（{platform['id']}）离线：{detail}。"
                    "请确认小号仍在手机上登录，然后在服务器上重新登录桥接。"
                )

    async def watch(self, platforms):
        self.state.clear()
        while True:
            try:
                await self.check_accounts(platforms, time.monotonic())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the watcher alive
                logger.error("WeChat offline watcher failed: %s", str(exc))
            await asyncio.sleep(30)

    async def alert(self, text):
        logger.warning(text)
        for session in self.sessions():
            try:
                await self.context.send_message(session, MessageChain().message(text))
            except Exception as exc:  # one broken session must not block others
                logger.error("Could not send WeChat alert to %s: %s", session, str(exc))
